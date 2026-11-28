#!/usr/bin/env python3
"""
Overhead: a regional flight tracker map for a Raspberry Pi.

Run:   python3 flight_tracker.py
Open:  http://<pi-address>:8080   (from the Pi itself: http://localhost:8080)

Only the Python standard library is needed. The Pi fetches flight data only
while a browser tab has the page open; close the tab and the requests stop.

The free feeds answer one query per circle of up to 250 nautical miles, so a
1,000-mile radius is covered by a patchwork of overlapping circles that are
refreshed one after another. A full sweep takes roughly 30 seconds.

Data: airplanes.live, then adsb.lol for positions. adsbdb.com (free, community-run)
for routes and aircraft details, looked up only for flights you click on or that
are near you. Tracking a single flight also falls back to anonymous OpenSky.
"""

import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# ---- Settings -------------------------------------------------------------
HOME_LAT, HOME_LON = 44.4759, -73.2121   # Burlington, VT. Change to taste.
RADIUS_MI = 1000                         # how far out to show aircraft
PORT = 8080

TILE_NM = 250                  # the most the free feeds allow per query
TILE_SPACING_NM = 420          # just under 250*sqrt(3), so the circles overlap slightly
TILE_PAUSE_SECONDS = 0.6       # extra politeness between queries
TILE_MAX_AGE_SECONDS = 150     # drop a section that hasn't refreshed in this long
VIEW_TIMEOUT_SECONDS = 45      # stop fetching this long after the last page request
CACHE_SECONDS = 3.0            # for single-flight tracking lookups
MIN_GAP_SECONDS = 1.1          # stay under the 1 request/sec limit
USER_AGENT = "pi-flight-tracker/1.1"
SOURCES = [
    ("airplanes.live", "https://api.airplanes.live/v2"),
    ("adsb.lol", "https://api.adsb.lol/v2"),
]

ADSBDB = "https://api.adsbdb.com/v0"      # aircraft details and routes
EXT_PAUSE_SECONDS = 1.5                    # gap between adsbdb lookups
CALLSIGN_RE = re.compile(r"^[A-Z]{3}\d{1,4}[A-Z]{0,2}$")   # airline-style callsigns

RADIUS_NM = RADIUS_MI / 1.15078


def miles(lat1, lon1, lat2, lon2):
    r = math.pi / 180
    a = (math.sin((lat2 - lat1) * r / 2) ** 2
         + math.cos(lat1 * r) * math.cos(lat2 * r) * math.sin((lon2 - lon1) * r / 2) ** 2)
    return 2 * 3958.8 * math.asin(math.sqrt(a))


# ---- Upstream access ------------------------------------------------------
_upstream_lock = threading.Lock()
_last_by_host = {}


def http_json(url):
    """GET a URL as JSON, never faster than MIN_GAP_SECONDS per host."""
    host = urlparse(url).netloc
    with _upstream_lock:
        wait = MIN_GAP_SECONDS - (time.time() - _last_by_host.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                return json.load(resp)
        finally:
            _last_by_host[host] = time.time()


def normalize(a):
    """Turn one community-feed aircraft record into our simple shape."""
    if a.get("lat") is None or a.get("lon") is None:
        return None
    alt = a.get("alt_baro")
    ground = alt == "ground"
    if ground:
        alt = 0
    elif not isinstance(alt, (int, float)):
        alt = None
    return {
        "hex": str(a.get("hex", "")).lower(),
        "call": (a.get("flight") or "").strip(),
        "reg": a.get("r") or "",
        "type": a.get("t") or "",
        "desc": a.get("desc") or "",       # e.g. "BOEING 737-800"
        "op": a.get("ownOp") or "",        # owner/operator, when known
        "cat": a.get("category") or "",    # ADS-B emitter category, e.g. A3 = large
        "alt": alt,
        "ground": ground,
        "gs": a.get("gs"),
        "trk": a.get("track"),
        "vs": a.get("baro_rate", a.get("geom_rate")),
        "lat": a["lat"],
        "lon": a["lon"],
        "seen": a.get("seen_pos", a.get("seen", 0)) or 0,
    }


def community(path):
    """Try each community source in order. Returns (aircraft list, source name)."""
    last_error = None
    for name, base in SOURCES:
        try:
            data = http_json(base + path)
            found = [normalize(a) for a in (data.get("ac") or [])]
            out = [a for a in found if a]
            for a in out:
                fill_details(a)
            return out, name
        except Exception as exc:  # network error, rate limit, bad JSON...
            last_error = exc
    raise RuntimeError(f"all community sources failed: {last_error}")


def opensky_hex(hex_code):
    """Anonymous OpenSky fallback for one aircraft. Has no registration or type."""
    data = http_json("https://opensky-network.org/api/states/all?icao24=" + hex_code)
    out = []
    for s in data.get("states") or []:
        if s[5] is None or s[6] is None:
            continue
        out.append({
            "hex": s[0], "call": (s[1] or "").strip(), "reg": "", "type": "",
            "desc": "", "op": "", "cat": "",
            "alt": None if s[7] is None else round(s[7] * 3.28084),
            "ground": bool(s[8]),
            "gs": None if s[9] is None else s[9] * 1.94384,
            "trk": s[10],
            "vs": None if s[11] is None else s[11] * 196.85,
            "lat": s[6], "lon": s[5], "seen": 0,
        })
    return out


# ---- Position history (for drawing trails) --------------------------------
HISTORY = {}                      # hex -> [[lat, lon, alt, unix_time], ...]
HISTORY_LOCK = threading.Lock()
HISTORY_MAX_AGE = 60 * 60         # forget aircraft not seen for an hour
HISTORY_MAX_POINTS = 600


def record(aircraft):
    """Remember where each aircraft has been since the page was opened."""
    now = int(time.time())
    with HISTORY_LOCK:
        for a in aircraft:
            pts = HISTORY.setdefault(a["hex"], [])
            if pts:
                moved = (abs(a["lat"] - pts[-1][0])
                         + abs(a["lon"] - pts[-1][1]) * 0.7)
                if moved < 0.004:     # about 0.3 miles: not worth a point
                    continue
            pts.append([a["lat"], a["lon"], a["alt"], now])
            if len(pts) > HISTORY_MAX_POINTS:
                del pts[0]
        for h in [h for h, p in HISTORY.items() if now - p[-1][3] > HISTORY_MAX_AGE]:
            del HISTORY[h]


def trail_for(hex_code):
    with HISTORY_LOCK:
        return [[p[0], p[1]] for p in HISTORY.get(hex_code, [])]


# ---- Aircraft details and routes ---------------------------------------------
# Feeds sometimes leave out an aircraft's type from one update to the next, and
# different sources know different things. Remember every non-blank detail so
# a blank never replaces a good answer.
DETAIL_KEYS = ("type", "desc", "reg", "op", "cat", "model")
DETAILS = {}                      # hex -> best-known details


def remember_details(hex_code, src):
    d = DETAILS.setdefault(hex_code, {})
    for k in DETAIL_KEYS:
        if src.get(k):
            d[k] = src[k]
    if len(DETAILS) > 20000:
        del DETAILS[next(iter(DETAILS))]


def fill_details(a):
    """Remember what this record knows, then fill its blanks from earlier sightings."""
    remember_details(a["hex"], a)
    d = DETAILS.get(a["hex"], {})
    for k in DETAIL_KEYS:
        if not a.get(k) and d.get(k):
            a[k] = d[k]


def adsbdb_json(path):
    try:
        return http_json(ADSBDB + path)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"response": None}      # adsbdb doesn't know this one
        raise


def fetch_aircraft(hex_code):
    resp = adsbdb_json("/aircraft/" + hex_code.upper()).get("response")
    ac = resp.get("aircraft") if isinstance(resp, dict) else None
    if not ac:
        return None
    return {
        "type": ac.get("icao_type") or "",
        "model": " ".join(x for x in (ac.get("manufacturer"), ac.get("type")) if x),
        "reg": ac.get("registration") or "",
        "op": ac.get("registered_owner") or "",
    }


def fetch_route(callsign):
    resp = adsbdb_json("/callsign/" + callsign).get("response")
    fr = resp.get("flightroute") if isinstance(resp, dict) else None
    if not fr:
        return None

    def airport(x):
        try:
            return {"iata": x.get("iata_code") or "", "icao": x.get("icao_code") or "",
                    "name": x.get("name") or "", "city": x.get("municipality") or "",
                    "lat": float(x["latitude"]), "lon": float(x["longitude"])}
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    origin, dest = airport(fr.get("origin")), airport(fr.get("destination"))
    if not origin or not dest or origin["icao"] == dest["icao"]:
        return None
    return {"origin": origin, "dest": dest,
            "airline": (fr.get("airline") or {}).get("name") or "",
            "flight": fr.get("callsign_iata") or ""}


EXT_FETCH = {"rt": fetch_route, "ac": fetch_aircraft}
EXT_CACHE = {}                    # (kind, key) -> (expires_at, value)
EXT_QUEUE = []                    # lookups waiting for the background worker
EXT_LOCK = threading.Lock()


def ext_get(kind, key, priority=False):
    """Returns (value, known). If not known yet, queues a lookup and returns (None, False)."""
    k = (kind, key)
    now = time.time()
    with EXT_LOCK:
        hit = EXT_CACHE.get(k)
        if hit and hit[0] > now:
            return hit[1], True
        if k in EXT_QUEUE:
            if priority:
                EXT_QUEUE.remove(k)
                EXT_QUEUE.insert(0, k)
        elif priority:
            EXT_QUEUE.insert(0, k)
        else:
            EXT_QUEUE.append(k)
        del EXT_QUEUE[80:]
    return None, False


def ext_worker():
    """Runs queued adsbdb lookups one at a time, and only while someone is watching."""
    while True:
        if time.time() - _last_view > VIEW_TIMEOUT_SECONDS:
            time.sleep(1)
            continue
        with EXT_LOCK:
            k = EXT_QUEUE.pop(0) if EXT_QUEUE else None
        if k is None:
            time.sleep(0.5)
            continue
        kind, key = k
        try:
            value = EXT_FETCH[kind](key)
            ttl = 24 * 3600 if value else 1800
        except Exception:
            value, ttl = None, 60     # try again in a minute
        now = time.time()
        with EXT_LOCK:
            EXT_CACHE[k] = (now + ttl, value)
            if len(EXT_CACHE) > 5000:
                for old in [o for o, (t, _) in EXT_CACHE.items() if t < now]:
                    del EXT_CACHE[old]
        if kind == "ac" and value:
            remember_details(key, value)
        time.sleep(EXT_PAUSE_SECONDS)


# ---- Regional view: a patchwork of circles ---------------------------------
def make_tiles():
    """Centers of overlapping circles covering the radius, nearest to home first."""
    step = TILE_SPACING_NM
    rows = int(RADIUS_NM / (step * 0.866)) + 2
    tiles = []
    for j in range(-rows, rows + 1):
        y = j * step * math.sqrt(3) / 2
        for i in range(-rows, rows + 1):
            x = step * (i + (0.5 if j % 2 else 0))
            if math.hypot(x, y) <= RADIUS_NM + 150:
                lat = HOME_LAT + y / 60.0
                lon = HOME_LON + x / (60.0 * math.cos(math.radians(lat)))
                tiles.append((round(lat, 4), round(lon, 4)))
    tiles.sort(key=lambda t: miles(HOME_LAT, HOME_LON, t[0], t[1]))
    return tiles


TILES = make_tiles()
TILE_STATE = {}                   # tile index -> (fetched_at, [aircraft])
TILE_LOCK = threading.Lock()
REGION_INFO = {"source": "", "error": ""}
_last_view = 0.0


def touch():
    """Called whenever a browser asks for the map; wakes the background fetcher."""
    global _last_view
    _last_view = time.time()


def region_worker():
    idx = 0
    while True:
        if time.time() - _last_view > VIEW_TIMEOUT_SECONDS:
            time.sleep(1)         # nobody is looking: make no requests
            continue
        lat, lon = TILES[idx]
        try:
            found, source = community(f"/point/{lat}/{lon}/{TILE_NM}")
            inside = [a for a in found
                      if miles(HOME_LAT, HOME_LON, a["lat"], a["lon"]) <= RADIUS_MI]
            with TILE_LOCK:
                TILE_STATE[idx] = (time.time(), inside)
                REGION_INFO.update(source=source, error="")
            record(inside)
        except Exception:
            with TILE_LOCK:
                REGION_INFO["error"] = "Flight data unavailable. Retrying..."
            time.sleep(5)
        idx = (idx + 1) % len(TILES)
        time.sleep(TILE_PAUSE_SECONDS)


REGION_KEYS = ("hex", "call", "type", "cat", "alt", "ground", "gs", "trk", "vs", "lat", "lon")


def region_snapshot():
    """Merge the latest result of every circle into one list, newest data winning."""
    now = time.time()
    with TILE_LOCK:
        items = list(TILE_STATE.values())
        info = dict(REGION_INFO)
    best = {}
    ready = 0
    for fetched, aircraft in items:
        if now - fetched > TILE_MAX_AGE_SECONDS:
            continue
        ready += 1
        for a in aircraft:
            age = (now - fetched) + a.get("seen", 0)
            cur = best.get(a["hex"])
            if cur is None or age < cur[0]:
                best[a["hex"]] = (age, a)
    out = []
    for _, a in best.values():
        slim = {k: a[k] for k in REGION_KEYS}
        slim["lat"] = round(slim["lat"], 4)
        slim["lon"] = round(slim["lon"], 4)
        for k in ("gs", "vs", "trk"):
            if isinstance(slim[k], float):
                slim[k] = round(slim[k])
        out.append(slim)
    return {
        "source": info["source"], "error": info["error"], "time": int(now),
        "tiles_ready": ready, "tiles_total": len(TILES), "aircraft": out,
    }


# ---- Single-flight tracking -----------------------------------------------
def get_track(query):
    """Find one aircraft by callsign (e.g. JBU123) or 6-character hex code."""
    q = re.sub(r"[^A-Za-z0-9]", "", query).upper()
    if not q:
        return {"source": None, "time": int(time.time()), "aircraft": None, "trail": []}
    looks_like_hex = re.fullmatch(r"[0-9A-F]{6}", q) is not None
    aircraft, source = [], None
    try:
        if looks_like_hex:
            aircraft, source = community(f"/hex/{q.lower()}")
        if not aircraft:
            aircraft, source = community(f"/callsign/{q}")
    except Exception:
        if not looks_like_hex:
            raise
        aircraft, source = opensky_hex(q.lower()), "OpenSky"
        for a in aircraft:
            fill_details(a)
    found = aircraft[0] if aircraft else None
    route, pending = None, False
    if found:
        record([found])
        if re.fullmatch(r"[0-9a-f]{6}", found["hex"]):
            info, known = ext_get("ac", found["hex"], priority=True)
            pending = pending or not known
            if info:
                remember_details(found["hex"], info)
                fill_details(found)
        if CALLSIGN_RE.fullmatch(found["call"]):
            route, known = ext_get("rt", found["call"], priority=True)
            pending = pending or not known
    return {
        "source": source,
        "time": int(time.time()),
        "aircraft": found,
        "matches": len(aircraft),
        "trail": trail_for(found["hex"]) if found else [],
        "route": route,
        "pending": pending,
    }


_cache = {}
_cache_lock = threading.Lock()


def cached(key, fn):
    with _cache_lock:
        now = time.time()
        for k in [k for k, (t, _) in _cache.items() if now - t > 60]:
            del _cache[k]
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        value = fn()
        _cache[key] = (time.time(), value)
        return value


# ---- Web page -------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Overhead</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Barlow+Semi+Condensed:wght@400;500;600&display=swap">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<style>
:root{
  --ink:#0b1117; --panel:#111a22; --line:#22323f; --text:#dce7ef; --muted:#7d91a1;
  --accent:#ffb347; --ok:#5fd0a0; --bad:#ff7a6b;
  font-family:"Barlow Semi Condensed","Arial Narrow",system-ui,sans-serif;
  font-size:16px;
}
@media (min-width:2200px){ :root{font-size:22px} }
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:var(--ink);color:var(--text)}
body{display:grid;grid-template-rows:auto 1fr;font-variant-numeric:tabular-nums}
header{display:flex;flex-wrap:wrap;gap:.75rem 1.5rem;align-items:center;padding:.6rem 1rem;border-bottom:1px solid var(--line);background:var(--panel)}
h1{font-size:1.25rem;font-weight:600;margin:0;letter-spacing:.01em}
form{display:flex;gap:.5rem;flex:1;min-width:16rem;max-width:30rem}
input[type=text]{flex:1;min-width:0;padding:.45rem .7rem;border:1px solid var(--line);border-radius:.35rem;background:var(--ink);color:var(--text);font:inherit}
input[type=text]::placeholder{color:var(--muted)}
button{padding:.45rem .9rem;border:1px solid var(--line);border-radius:.35rem;background:#182530;color:var(--text);font:inherit;cursor:pointer}
button:hover{border-color:var(--muted)}
button.primary{background:var(--accent);border-color:var(--accent);color:#1a1205;font-weight:600}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
label.opt{display:flex;gap:.4rem;align-items:center;color:var(--muted);font-size:.95rem;cursor:pointer}
#status{margin-left:auto;display:flex;flex-wrap:wrap;gap:.3rem 1.2rem;color:var(--muted);font-size:.95rem}
#status .err{color:var(--bad)}
main{display:grid;grid-template-columns:1fr 24rem;min-height:0}
#map{min-height:0;background:var(--ink)}
aside{border-left:1px solid var(--line);background:var(--panel);overflow:auto;min-height:0}
@media (max-width:800px){
  main{grid-template-columns:1fr;grid-template-rows:60vh auto}
  aside{border-left:0;border-top:1px solid var(--line)}
  #status{margin-left:0}
}
.leaflet-container{background:var(--ink);font-family:inherit}
.basemap{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9) saturate(.6)}
.leaflet-tooltip{background:var(--panel);color:var(--text);border:1px solid var(--line);box-shadow:none;font-weight:500}
.leaflet-tooltip-top:before{border-top-color:var(--line)}
.leaflet-control-attribution{background:rgba(11,17,23,.7)!important;color:var(--muted)!important}
.leaflet-control-attribution a{color:var(--muted)!important}
.ac{position:absolute}
.ac svg{width:26px;height:26px;fill:var(--c,#9ab);stroke:var(--ink);stroke-width:.9;filter:drop-shadow(0 0 3px rgba(0,0,0,.7));transition:transform .6s linear}
.ac.sel::after{content:"";position:absolute;inset:-5px;border:2px solid var(--accent);border-radius:50%}
#track{padding:1rem;border-bottom:1px solid var(--line)}
#track h2{margin:0;font-size:2.4rem;line-height:1;font-weight:600;letter-spacing:.01em}
#track .kind{margin:.5rem 0 0;font-size:1.35rem;font-weight:500}
#track .sub{margin:.25rem 0 .8rem;color:var(--muted)}
#track .phase{display:inline-block;padding:.1rem .6rem;border-radius:99px;background:var(--accent);color:#1a1205;font-weight:600;font-size:.95rem}
#track dl{display:grid;grid-template-columns:1fr 1fr;gap:.7rem 1rem;margin:1rem 0 .9rem}
#track dt{color:var(--muted);font-size:.85rem}
#track dd{margin:0;font-size:1.3rem;font-weight:500}
#track .wait{color:var(--muted);margin:.6rem 0 .9rem}
#list{width:100%;border-collapse:collapse}
#list caption{text-align:left;padding:.8rem 1rem .4rem;color:var(--muted);font-size:.9rem}
#list th{text-align:left;font-weight:400;color:var(--muted);font-size:.85rem;padding:.25rem .5rem;position:sticky;top:0;background:var(--panel)}
#list td{padding:.4rem .5rem;border-top:1px solid var(--line);cursor:pointer}
#list tr:hover td{background:#16222c}
#list td:first-child,#list th:first-child{padding-left:1rem}
#list .num{text-align:right}
#list .dot{display:inline-block;width:.6rem;height:.6rem;border-radius:50%;margin-right:.5rem;background:var(--c)}
#list tr.sel td{background:#1d2a35}
</style>
</head>
<body>
<header>
  <h1>Overhead</h1>
  <form id="search" autocomplete="off">
    <input id="q" type="text" placeholder="Track a flight: callsign or hex (e.g. JBU123)" aria-label="Callsign or hex code to track">
    <button class="primary" type="submit">Track</button>
  </form>
  <label class="opt"><input id="ground" type="checkbox"> Show aircraft on the ground</label>
  <div id="status" aria-live="polite"></div>
</header>
<main>
  <div id="map" role="application" aria-label="Flight map"></div>
  <aside>
    <section id="track" hidden></section>
    <table id="list"></table>
  </aside>
</main>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<script>
const HOME=[__LAT__,__LON__], RADIUS_MI=__RADIUS_MI__, POLL_MS=6000, PLANE_ZOOM=7, LIST_MAX=100;
const PLANE='<svg viewBox="0 0 24 24"><path d="M12 1.5l2.1 7.2 8.4 4.3v2.3l-8.4-2.3-.6 5.1 2.6 2.1v1.6L12 21.2l-4.1 1.1v-1.6l2.6-2.1-.6-5.1-8.4 2.3v-2.3l8.4-4.3z"/></svg>';

// Readable names for common aircraft type codes (used when the feed gives only a code).
const TYPES={
  B712:'Boeing 717-200',B731:'Boeing 737-100',B733:'Boeing 737-300',B734:'Boeing 737-400',B735:'Boeing 737-500',
  B736:'Boeing 737-600',B737:'Boeing 737-700',B738:'Boeing 737-800',B739:'Boeing 737-900',
  B37M:'Boeing 737 MAX 7',B38M:'Boeing 737 MAX 8',B39M:'Boeing 737 MAX 9',B3XM:'Boeing 737 MAX 10',
  B744:'Boeing 747-400',B748:'Boeing 747-8',B752:'Boeing 757-200',B753:'Boeing 757-300',
  B762:'Boeing 767-200',B763:'Boeing 767-300',B764:'Boeing 767-400',
  B772:'Boeing 777-200',B77L:'Boeing 777-200LR',B773:'Boeing 777-300',B77W:'Boeing 777-300ER',
  B788:'Boeing 787-8 Dreamliner',B789:'Boeing 787-9 Dreamliner',B78X:'Boeing 787-10 Dreamliner',
  A318:'Airbus A318',A319:'Airbus A319',A320:'Airbus A320',A321:'Airbus A321',
  A19N:'Airbus A319neo',A20N:'Airbus A320neo',A21N:'Airbus A321neo',
  A306:'Airbus A300-600',A310:'Airbus A310',A332:'Airbus A330-200',A333:'Airbus A330-300',A339:'Airbus A330-900neo',
  A343:'Airbus A340-300',A346:'Airbus A340-600',A359:'Airbus A350-900',A35K:'Airbus A350-1000',A388:'Airbus A380-800',
  BCS1:'Airbus A220-100',BCS3:'Airbus A220-300',
  E135:'Embraer ERJ-135',E145:'Embraer ERJ-145',E170:'Embraer 170',E75L:'Embraer 175',E75S:'Embraer 175',
  E190:'Embraer 190',E195:'Embraer 195',E290:'Embraer E190-E2',E295:'Embraer E195-E2',
  CRJ2:'Bombardier CRJ-200',CRJ7:'Bombardier CRJ-700',CRJ9:'Bombardier CRJ-900',CRJX:'Bombardier CRJ-1000',
  DH8A:'Dash 8-100',DH8B:'Dash 8-200',DH8C:'Dash 8-300',DH8D:'Dash 8 Q400',
  AT43:'ATR 42',AT45:'ATR 42-500',AT72:'ATR 72',AT76:'ATR 72-600',
  SF34:'Saab 340',J328:'Fairchild Dornier 328',B190:'Beechcraft 1900',
  C150:'Cessna 150',C152:'Cessna 152',C172:'Cessna 172 Skyhawk',C177:'Cessna 177 Cardinal',C182:'Cessna 182 Skylane',
  C206:'Cessna 206',C208:'Cessna 208 Caravan',C210:'Cessna 210 Centurion',C310:'Cessna 310',C340:'Cessna 340',
  C402:'Cessna 402',C421:'Cessna 421',C441:'Cessna 441 Conquest',
  C25A:'Cessna Citation CJ2',C25B:'Cessna Citation CJ3',C25C:'Cessna Citation CJ4',C510:'Cessna Citation Mustang',
  C525:'Cessna Citation CJ1',C550:'Cessna Citation II',C560:'Cessna Citation V',C56X:'Cessna Citation Excel',
  C680:'Cessna Citation Sovereign',C700:'Cessna Citation Longitude',C750:'Cessna Citation X',
  PA28:'Piper PA-28 Cherokee',PA32:'Piper PA-32 Saratoga',PA34:'Piper PA-34 Seneca',PA44:'Piper PA-44 Seminole',
  PA46:'Piper PA-46 Malibu',P28A:'Piper Cherokee',P28R:'Piper Arrow',P32R:'Piper Lance',
  BE20:'Beechcraft King Air 200',BE35:'Beechcraft Bonanza',BE36:'Beechcraft Bonanza A36',BE58:'Beechcraft Baron 58',
  BE9L:'Beechcraft King Air 90',BE10:'Beechcraft King Air 100',B350:'Beechcraft King Air 350',
  SR20:'Cirrus SR20',SR22:'Cirrus SR22',SF50:'Cirrus Vision Jet',PC12:'Pilatus PC-12',PC24:'Pilatus PC-24',
  TBM7:'Daher TBM 700',TBM8:'Daher TBM 850',TBM9:'Daher TBM 900',
  GLF4:'Gulfstream IV',GLF5:'Gulfstream V',GLF6:'Gulfstream G650',GLEX:'Bombardier Global Express',
  CL30:'Bombardier Challenger 300',CL35:'Bombardier Challenger 350',CL60:'Bombardier Challenger 600',
  FA50:'Dassault Falcon 50',FA7X:'Dassault Falcon 7X',F900:'Dassault Falcon 900',F2TH:'Dassault Falcon 2000',
  E50P:'Embraer Phenom 100',E55P:'Embraer Phenom 300',LJ35:'Learjet 35',LJ45:'Learjet 45',LJ60:'Learjet 60',
  H25B:'Hawker 800',R44:'Robinson R44',R22:'Robinson R22',EC35:'Airbus H135',EC45:'Airbus H145',
  B06:'Bell 206 JetRanger',B407:'Bell 407',B429:'Bell 429',S76:'Sikorsky S-76',
  C130:'Lockheed C-130 Hercules',C17:'Boeing C-17 Globemaster III',K35R:'Boeing KC-135 Stratotanker',
  KC10:'McDonnell Douglas KC-10 Extender',E3CF:'Boeing E-3 Sentry',P8:'Boeing P-8 Poseidon'
};

const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const tc=s=>String(s||'').toLowerCase().replace(/\b[a-z]/g,c=>c.toUpperCase());
const st={region:[],source:'',updated:0,error:'',ready:0,total:0,q:'',label:'',trackAc:null,follow:true};
let byHex=new Map();
const markers=new Map();

const map=L.map('map',{preferCanvas:true});
// Set the starting view first (the whole radius); Leaflet layers need a view before they can be sized.
map.fitBounds(L.latLng(HOME).toBounds(RADIUS_MI*1609.34*2));
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{
  maxZoom:18,className:'basemap',
  attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
const ring=L.circle(HOME,{radius:RADIUS_MI*1609.34,color:'#3a5266',weight:1,dashArray:'6 6',fill:false,interactive:false}).addTo(map);
L.circleMarker(HOME,{radius:4,color:'#ffb347',fillColor:'#ffb347',fillOpacity:1,weight:1}).addTo(map).bindTooltip('Home');
const trailLine=L.polyline([],{color:'#ffb347',weight:3,opacity:.9,lineJoin:'round',interactive:false}).addTo(map);

function miles(lat,lon){
  const r=Math.PI/180,R=3958.8,a=Math.sin((lat-HOME[0])*r/2)**2+Math.cos(HOME[0]*r)*Math.cos(lat*r)*Math.sin((lon-HOME[1])*r/2)**2;
  return 2*R*Math.asin(Math.sqrt(a));
}
function color(a){
  if(a.ground) return '#6b7c89';
  const t=Math.min(Math.max((a.alt??0)/40000,0),1);
  return `hsl(${Math.round(35+160*t)} 85% 60%)`;
}
function fmtAlt(a){
  if(a.ground) return 'ground';
  if(a.alt==null) return 'n/a';
  return a.alt>=18000?'FL'+Math.round(a.alt/100):a.alt.toLocaleString()+' ft';
}
function phase(a){
  if(a.ground) return 'On the ground';
  if(a.vs>=500) return 'Climbing';
  if(a.vs<=-500) return 'Descending';
  return a.alt==null?'Airborne':'Level';
}
const name=a=>a.call||a.hex.toUpperCase();
const typeName=a=>TYPES[a.type]||(a.desc?tc(a.desc):'')||a.type||'Unknown aircraft type';
const label=a=>`${name(a)}${a.type?' '+a.type:''} ${fmtAlt(a)}`;
const isTracked=a=>st.trackAc&&st.trackAc.hex===a.hex;

function upsert(a,kind){
  let m=markers.get(a.hex);
  if(m&&m.kind!==kind){map.removeLayer(m.layer);markers.delete(a.hex);m=null;}
  if(!m){
    const hex=a.hex;
    const layer=kind==='plane'
      ?L.marker([a.lat,a.lon],{icon:L.divIcon({className:'ac',html:PLANE,iconSize:[26,26],iconAnchor:[13,13]})})
      :L.circleMarker([a.lat,a.lon],{radius:3.5,weight:1,color:'#0b1117',fillOpacity:.95});
    layer.bindTooltip(()=>esc(label(byHex.get(hex)||a)),{direction:'top',offset:kind==='plane'?[0,-12]:[0,-4]});
    layer.on('click',()=>startTrack(hex));
    layer.addTo(map);
    m={kind,layer};
    markers.set(hex,m);
  }
  m.layer.setLatLng([a.lat,a.lon]);
  if(kind==='plane'){
    const el=m.layer.getElement();
    el.style.setProperty('--c',color(a));
    el.firstElementChild.style.transform=`rotate(${a.trk||0}deg)`;
    el.classList.toggle('sel',isTracked(a));
    m.layer.setZIndexOffset(isTracked(a)?1000:0);
  }else{
    m.layer.setStyle({fillColor:color(a)});
  }
}

function visibleAircraft(){
  const out=new Map();
  for(const a of st.region) if($('#ground').checked||!a.ground) out.set(a.hex,a);
  if(st.trackAc) out.set(st.trackAc.hex,Object.assign({},out.get(st.trackAc.hex),st.trackAc));
  return [...out.values()];
}

// Zoomed out: cheap dots. Zoomed in: rotated plane icons, only for what is on screen.
function renderMap(){
  const bounds=map.getBounds().pad(0.25), zoomedIn=map.getZoom()>=PLANE_ZOOM, keep=new Set();
  for(const a of byHex.values()){
    const tr=isTracked(a);
    if(!tr&&!bounds.contains([a.lat,a.lon])) continue;
    upsert(a,(tr||zoomedIn)?'plane':'dot');
    keep.add(a.hex);
  }
  for(const [hex,m] of markers) if(!keep.has(hex)){map.removeLayer(m.layer);markers.delete(hex);}
}

function render(){
  const list=visibleAircraft();
  byHex=new Map(list.map(a=>[a.hex,a]));
  renderMap();

  const rows=list.map(a=>({a,d:miles(a.lat,a.lon)})).sort((x,y)=>x.d-y.d);
  const shown=rows.slice(0,LIST_MAX);
  const caption=rows.length>LIST_MAX?`${rows.length.toLocaleString()} aircraft in range. Nearest ${LIST_MAX} shown.`
    :(rows.length?`${rows.length} aircraft in range, nearest first`:'Loading the area. Planes appear as each section arrives; a full sweep takes about 30 seconds.');
  $('#list').innerHTML=`<caption>${esc(caption)}</caption>
    <thead><tr><th>Flight</th><th>Type</th><th class="num">Altitude</th><th class="num">Speed</th><th class="num">Miles</th></tr></thead><tbody>`+
    shown.map(({a,d})=>`<tr data-hex="${esc(a.hex)}" class="${isTracked(a)?'sel':''}" style="--c:${color(a)}" title="${esc(typeName(a))}">
      <td><span class="dot"></span>${esc(name(a))}</td><td>${esc(a.type)}</td>
      <td class="num">${esc(fmtAlt(a))}</td><td class="num">${a.gs!=null?Math.round(a.gs)+' kt':''}</td>
      <td class="num">${d.toFixed(0)}</td></tr>`).join('')+'</tbody>';

  renderTrack();
  renderStatus();
}

function renderTrack(){
  const box=$('#track');
  if(!st.q){box.hidden=true;return;}
  box.hidden=false;
  const a=st.trackAc;
  if(!a){
    box.innerHTML=`<h2>${esc(st.label)}</h2><p class="wait">Not seen yet. Checking every few seconds; it will appear when it is airborne and in range of a receiver.</p><button id="stop">Stop tracking</button>`;
  }else{
    box.innerHTML=`<h2>${esc(name(a))}</h2>
      <p class="kind">${esc(typeName(a))}</p>
      <p class="sub">${esc([a.reg,a.type,tc(a.op),a.hex.toUpperCase()].filter(Boolean).join('  '))}</p>
      <span class="phase">${phase(a)}</span>
      <dl>
        <div><dt>Altitude</dt><dd>${esc(fmtAlt(a))}</dd></div>
        <div><dt>Ground speed</dt><dd>${a.gs!=null?Math.round(a.gs)+' kt':'n/a'}</dd></div>
        <div><dt>Vertical rate</dt><dd>${a.vs!=null?Math.round(a.vs).toLocaleString()+' fpm':'n/a'}</dd></div>
        <div><dt>Heading</dt><dd>${a.trk!=null?Math.round(a.trk)+'°':'n/a'}</dd></div>
        <div><dt>From home</dt><dd>${Math.round(miles(a.lat,a.lon)).toLocaleString()} mi</dd></div>
        <div><dt>Position age</dt><dd>${Math.round(a.seen||0)} s</dd></div>
      </dl>
      <label class="opt"><input id="follow" type="checkbox" ${st.follow?'checked':''}> Keep it centered</label>
      <p></p><button id="stop">Stop tracking</button>`;
  }
}

function renderStatus(){
  if(st.error){$('#status').innerHTML=`<span class="err">${esc(st.error)}</span>`;return;}
  if(!st.source){$('#status').innerHTML='<span>Loading…</span>';return;}
  const t=new Date(st.updated*1000).toLocaleTimeString();
  $('#status').innerHTML=`<span>Source: ${esc(st.source)}</span><span>${st.region.length.toLocaleString()} aircraft</span>`+
    (st.ready<st.total?`<span>Loading area: ${st.ready} of ${st.total} sections</span>`:'')+`<span>Updated ${esc(t)}</span>`;
}

async function getJSON(url){
  const r=await fetch(url,{cache:'no-store'});
  const d=await r.json();
  if(!r.ok) throw new Error(d.error||'Request failed');
  return d;
}

async function loadRegion(){
  try{
    const d=await getJSON('/api/region');
    st.region=d.aircraft;st.source=d.source;st.updated=d.time;st.ready=d.tiles_ready;st.total=d.tiles_total;
    st.error=d.error&&!d.aircraft.length?d.error:'';
  }catch(e){st.error="Can't reach the Pi. Retrying…";}
}

async function loadTrack(){
  const q=st.q;
  if(!q) return;
  try{
    const d=await getJSON('/api/track?q='+encodeURIComponent(q));
    if(q!==st.q) return;
    st.trackAc=d.aircraft;
    trailLine.setLatLngs(d.trail||[]);
    if(d.aircraft){
      st.q=d.aircraft.hex; // lock onto this exact airframe
      if(st.follow) map.panTo([d.aircraft.lat,d.aircraft.lon],{animate:true});
    }
  }catch(e){/* keep the last known position */}
}

async function tick(){
  if(document.hidden) return; // nothing is fetched while the tab is hidden
  await Promise.all([loadRegion(),loadTrack()]);
  render();
}

function startTrack(q,lbl){
  const known=st.region.find(a=>a.hex===q);
  st.q=q;st.label=lbl||(known?name(known):q.toUpperCase());
  st.trackAc=known||null;   // show what we already know right away
  st.follow=true;
  trailLine.setLatLngs([]);
  render();
  loadTrack().then(render);
}
function stopTrack(){
  st.q='';st.trackAc=null;trailLine.setLatLngs([]);render();
}

$('#search').addEventListener('submit',e=>{
  e.preventDefault();
  const v=$('#q').value.trim();
  if(v) startTrack(v,v.toUpperCase()); else stopTrack();
});
$('#ground').addEventListener('change',render);
$('#list').addEventListener('click',e=>{
  const tr=e.target.closest('tr[data-hex]');
  if(tr) startTrack(tr.dataset.hex);
});
$('#track').addEventListener('click',e=>{if(e.target.id==='stop') stopTrack();});
$('#track').addEventListener('change',e=>{if(e.target.id==='follow') st.follow=e.target.checked;});
map.on('moveend zoomend',renderMap);
document.addEventListener('visibilitychange',()=>{if(!document.hidden) tick();});

tick();
setInterval(tick,POLL_MS);
</script>
</body>
</html>
"""


# ---- HTTP server ----------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # keep the terminal quiet

    def send_body(self, status, content_type, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, obj):
        self.send_body(status, "application/json", json.dumps(obj, separators=(",", ":")))

    def do_GET(self):
        url = urlparse(self.path)
        try:
            if url.path == "/":
                touch()
                page = (PAGE.replace("__LAT__", str(HOME_LAT))
                            .replace("__LON__", str(HOME_LON))
                            .replace("__RADIUS_MI__", str(RADIUS_MI)))
                self.send_body(200, "text/html; charset=utf-8", page)
            elif url.path == "/api/region":
                touch()
                self.send_json(200, region_snapshot())
            elif url.path == "/api/routes":
                touch()
                wanted = parse_qs(url.query).get("c", [""])[0].upper().split(",")
                out = {}
                for c in [c for c in wanted if CALLSIGN_RE.fullmatch(c)][:40]:
                    value, known = ext_get("rt", c)
                    if known:
                        out[c] = value
                self.send_json(200, {"routes": out})
            elif url.path == "/api/track":
                touch()
                q = parse_qs(url.query).get("q", [""])[0][:20]
                self.send_json(200, cached("track:" + q.upper(), lambda: get_track(q)))
            else:
                self.send_json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.send_json(502, {"error": str(exc)})


if __name__ == "__main__":
    threading.Thread(target=region_worker, daemon=True).start()
    threading.Thread(target=ext_worker, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Overhead is running: {len(TILES)} map sections cover a {RADIUS_MI}-mile radius.")
    print(f"Open http://localhost:{PORT} (or this Pi's address on your network). Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
