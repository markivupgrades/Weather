#!/usr/bin/env python3
"""Overhead: a worldwide flight tracker map for a Raspberry Pi."""
import json, math, re, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME_LAT, HOME_LON = 44.4759, -73.2121
START_MI, PORT = 50, 8080          # the map opens zoomed to this radius around home
TILE_NM, TILE_ROW_DEG, TILE_SPACING_NM = 250, 6, 330   # world grid of 250 nm lookups
MAX_VIEW_TILES, TILE_MIN_REFRESH_SECONDS = 150, 5      # most lookups kept fresh at once
TILE_PAUSE_SECONDS, TILE_MAX_AGE_SECONDS = .6, 150
VIEW_TIMEOUT_SECONDS, CACHE_SECONDS, MIN_GAP_SECONDS = 45, 3.0, 1.1
USER_AGENT = "pi-flight-tracker/1.1"
# (name, base for /hex and /callsign lookups, area-search URL). airplanes.live closed its free API in 2026 (403 for non-feeders).
SOURCES = [("adsb.fi", "https://opendata.adsb.fi/api/v2", "https://opendata.adsb.fi/api/v3/lat/{0}/lon/{1}/dist/{2}"),
           ("adsb.lol", "https://api.adsb.lol/v2", None)]
ADSBDB, EXT_PAUSE_SECONDS = "https://api.adsbdb.com/v0", 1.5
CALLSIGN_RE = re.compile(r"^[A-Z]{3}\d{1,4}[A-Z]{0,2}$")


def miles(lat1, lon1, lat2, lon2):
    r = math.pi / 180
    a = math.sin((lat2-lat1)*r/2)**2 + math.cos(lat1*r)*math.cos(lat2*r)*math.sin((lon2-lon1)*r/2)**2
    return 2 * 3958.8 * math.asin(math.sqrt(a))


_gap_lock, _next_slot = threading.Lock(), {}
def http_json(url):
    host = urlparse(url).netloc
    with _gap_lock:  # only reserves a start time for this host; never held during the request itself
        slot = max(time.time(), _next_slot.get(host, 0)); _next_slot[host] = slot + MIN_GAP_SECONDS
    if slot > time.time(): time.sleep(slot - time.time())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp: return json.load(resp)


DETAIL_KEYS = ("type", "desc", "reg", "op", "cat", "model")
DETAILS, DETAILS_LOCK = {}, threading.Lock()
def remember_details(hex_code, src):
    with DETAILS_LOCK:
        d = DETAILS.setdefault(hex_code, {})
        for k in DETAIL_KEYS:
            if src.get(k): d[k] = src[k]
        if len(DETAILS) > 20000: DETAILS.pop(next(iter(DETAILS)))
def fill_details(a):
    remember_details(a["hex"], a)
    with DETAILS_LOCK: details = dict(DETAILS.get(a["hex"], {}))
    for k in DETAIL_KEYS:
        if not a.get(k) and details.get(k): a[k] = details[k]
    return a


def normalize(a):
    if a.get("lat") is None or a.get("lon") is None: return None
    alt = a.get("alt_baro")
    ground = alt == "ground"
    if ground: alt = 0
    elif not isinstance(alt, (int, float)): alt = None
    return {"hex": str(a.get("hex", "")).lower(), "call": (a.get("flight") or "").strip(),
            "reg": a.get("r") or "", "type": a.get("t") or "", "desc": a.get("desc") or "",
            "op": a.get("ownOp") or "", "cat": a.get("category") or "", "alt": alt,
            "ground": ground, "gs": a.get("gs"), "trk": a.get("track"),
            "vs": a.get("baro_rate", a.get("geom_rate")), "lat": a["lat"], "lon": a["lon"],
            "seen": a.get("seen_pos", a.get("seen", 0)) or 0}
_bad_until, _why = {}, {}
def community(path):
    errors, now = [], time.time()
    for name, base, point in SOURCES:
        if _bad_until.get(name, 0) > now: errors.append(f"{name}: {_why.get(name, 'cooling down')}"); continue  # don't keep knocking on a door that just said no
        try:
            url = point.format(*path.split("/")[2:5]) if point and path.startswith("/point/") else base + path
            data = http_json(url)
            out = [normalize(a) for a in (data.get("ac") or data.get("aircraft") or [])]
            return [fill_details(a) for a in out if a], name
        except Exception as exc:
            errors.append(f"{name}: {exc}"); _why[name] = str(exc)
            if not isinstance(exc, urllib.error.HTTPError) or exc.code in (401, 403, 429) or exc.code >= 500: _bad_until[name] = time.time() + 60
    raise RuntimeError("all community sources failed: " + "; ".join(errors))
def opensky_hex(hex_code):
    data = http_json("https://opensky-network.org/api/states/all?icao24=" + hex_code)
    out = []
    for s in data.get("states") or []:
        if s[5] is None or s[6] is None: continue
        out.append(fill_details({"hex": s[0], "call": (s[1] or "").strip(), "reg": "", "type": "", "desc": "", "op": "", "cat": "",
            "alt": None if s[7] is None else round(s[7]*3.28084), "ground": bool(s[8]),
            "gs": None if s[9] is None else s[9]*1.94384, "trk": s[10],
            "vs": None if s[11] is None else s[11]*196.85, "lat": s[6], "lon": s[5], "seen": 0}))
    return out

HISTORY, HISTORY_LOCK = {}, threading.Lock()
def record(aircraft):
    now = int(time.time())
    with HISTORY_LOCK:
        for a in aircraft:
            pts = HISTORY.setdefault(a["hex"], [])
            if pts and abs(a["lat"]-pts[-1][0])+abs(a["lon"]-pts[-1][1])*.7 < .004: continue
            pts.append([a["lat"], a["lon"], a.get("alt"), now])
            if len(pts) > 600: del pts[0]
        for h in [h for h, p in HISTORY.items() if now-p[-1][3] > 3600]: del HISTORY[h]
def trail_for(h):
    with HISTORY_LOCK: return [[p[0], p[1]] for p in HISTORY.get(h, [])]


def adsbdb_json(path):
    try: return http_json(ADSBDB + path)
    except urllib.error.HTTPError as exc:
        if exc.code == 404: return {"response": None}
        raise
def fetch_aircraft(h):
    resp = adsbdb_json("/aircraft/"+h.upper()).get("response")
    ac = resp.get("aircraft") if isinstance(resp, dict) else None
    if not ac: return None
    return {"type": ac.get("icao_type") or "", "model": " ".join(x for x in (ac.get("manufacturer"), ac.get("type")) if x),
            "reg": ac.get("registration") or "", "op": ac.get("registered_owner") or ""}
def fetch_route(c):
    resp = adsbdb_json("/callsign/"+c).get("response")
    fr = resp.get("flightroute") if isinstance(resp, dict) else None
    if not fr: return None
    def airport(x):
        try:
            return {"iata": x.get("iata_code") or "", "icao": x.get("icao_code") or "", "name": x.get("name") or "",
                    "city": x.get("municipality") or "", "lat": float(x["latitude"]), "lon": float(x["longitude"])}
        except (AttributeError, KeyError, TypeError, ValueError): return None
    origin, dest = airport(fr.get("origin")), airport(fr.get("destination"))
    if not origin or not dest or origin["icao"] == dest["icao"]: return None
    return {"origin": origin, "dest": dest, "airline": (fr.get("airline") or {}).get("name") or "",
            "flight": fr.get("callsign_iata") or ""}

EXT_FETCH, EXT_CACHE, EXT_QUEUE, EXT_LOCK = {"rt": fetch_route, "ac": fetch_aircraft}, {}, [], threading.Lock()
def ext_get(kind, key, priority=False):
    k, now = (kind, key), time.time()
    with EXT_LOCK:
        hit = EXT_CACHE.get(k)
        if hit and hit[0] > now: return hit[1], True
        if k in EXT_QUEUE:
            if priority: EXT_QUEUE.remove(k); EXT_QUEUE.insert(0, k)
        elif priority: EXT_QUEUE.insert(0, k)
        else: EXT_QUEUE.append(k)
        del EXT_QUEUE[80:]
    return None, False

def ext_worker():
    while True:
        if time.time()-_last_view > VIEW_TIMEOUT_SECONDS: time.sleep(1); continue
        with EXT_LOCK: k = EXT_QUEUE.pop(0) if EXT_QUEUE else None
        if not k: time.sleep(.5); continue
        kind, key = k
        try: value = EXT_FETCH[kind](key); ttl = 86400 if value else 1800
        except Exception: value, ttl = None, 60
        now = time.time()
        with EXT_LOCK:
            EXT_CACHE[k] = (now+ttl, value)
            if len(EXT_CACHE) > 5000:
                for old in [o for o, (t, _) in EXT_CACHE.items() if t < now]: del EXT_CACHE[old]
        if kind == "ac" and value: remember_details(key, value)
        time.sleep(EXT_PAUSE_SECONDS)


def make_tiles():
    """A fixed grid covering the whole globe. Every point is within TILE_NM of some tile."""
    tiles = []
    for j in range(-90 // TILE_ROW_DEG, 90 // TILE_ROW_DEG + 1):
        lat = j * TILE_ROW_DEG
        if abs(lat) >= 90: tiles.append((float(lat), 0.0)); continue
        edge = max(0, abs(lat) - TILE_ROW_DEG / 2)  # edge of the band where degrees of longitude are widest
        n = max(1, math.ceil(360 * 60 * math.cos(math.radians(edge)) / TILE_SPACING_NM))
        for i in range(n): tiles.append((float(lat), round(-180 + 360 * (i + .5) / n, 4)))
    return tiles
TILES, TILE_STATE, TILE_LOCK = make_tiles(), {}, threading.Lock()
REGION_INFO, _last_view = {"source": "", "error": ""}, 0.0
_R = math.radians(TILE_NM / 60)
def lon_half(lat):
    c = math.cos(math.radians(lat))
    return 180 if c <= math.sin(_R) else math.degrees(math.asin(math.sin(_R) / c))
def box_around(lat, lon, mi):
    return (lat - mi/69.0, lon - mi/(69.17*math.cos(math.radians(lat))), lat + mi/69.0, lon + mi/(69.17*math.cos(math.radians(lat))))
VIEW = box_around(HOME_LAT, HOME_LON, START_MI * 1.5)  # (south, west, north, east) the browser is looking at
def set_view(raw):
    global VIEW
    try: s, w, n, e = (float(x) for x in raw.split(","))
    except ValueError: return
    if not all(map(math.isfinite, (s, w, n, e))): return
    s, n, w, e = max(-90, min(s, n)), min(90, max(s, n)), max(-180, min(w, e)), min(180, max(w, e))
    VIEW = (s, w, n, e)
def view_tiles():
    """Indexes of tiles touching the current view, nearest the middle first."""
    s, w, n, e = VIEW
    margin, hits = TILE_NM / 60, []
    for idx, (lat, lon) in enumerate(TILES):
        if lat < s - margin or lat > n + margin: continue
        half = lon_half(lat)
        if any(max(w - (lon + k), (lon + k) - e, 0) <= half for k in (-360, 0, 360)): hits.append(idx)
    cy, cx = (s + n) / 2, (w + e) / 2
    hits.sort(key=lambda i: miles(cy, cx, *TILES[i]))
    return hits
def touch():
    global _last_view
    _last_view = time.time()
LOCAL, LOCAL_REFRESH_SECONDS, LOCAL_MAX_AGE_SECONDS, _last_err, _fails = {"t": 0, "ac": [], "lat": 0, "lon": 0, "r": 0}, 2.5, 60, "", 0
def view_radius_nm():
    s, w, n, e = VIEW
    cy, cx = (s + n) / 2, (w + e) / 2
    return cy, cx, max(miles(cy, cx, y, x) for y in (s, n) for x in (w, e)) / 1.15078
def region_worker():
    global _last_err, _fails
    while True:
        if time.time()-_last_view > VIEW_TIMEOUT_SECONDS: time.sleep(1); continue
        cy, cx, r = view_radius_nm()
        try:
            if r <= TILE_NM:  # zoomed in: one small request covering just what is on screen
                want = min(TILE_NM, max(40, math.ceil(r * 1.25)))
                covered = LOCAL["t"] and miles(LOCAL["lat"], LOCAL["lon"], cy, cx) / 1.15078 + r <= LOCAL["r"]
                if covered and time.time()-LOCAL["t"] < LOCAL_REFRESH_SECONDS: time.sleep(.3); continue
                found, source = community(f"/point/{round(cy, 4)}/{round(cx, 4)}/{want}")
                with TILE_LOCK: LOCAL.update(t=time.time(), ac=found, lat=cy, lon=cx, r=want); REGION_INFO.update(source=source, error="")
            else:  # zoomed out: keep the world-grid tiles under the view fresh
                wanted = view_tiles()[:MAX_VIEW_TILES]
                if not wanted: time.sleep(1); continue
                with TILE_LOCK: fetched = {i: (TILE_STATE[i][0] if i in TILE_STATE else 0) for i in wanted}
                idx = min(wanted, key=lambda i: fetched[i])  # never-loaded first (nearest the middle), then the stalest
                if time.time()-fetched[idx] < TILE_MIN_REFRESH_SECONDS: time.sleep(.5); continue
                lat, lon = TILES[idx]
                found, source = community(f"/point/{lat}/{lon}/{TILE_NM}")
                with TILE_LOCK: TILE_STATE[idx] = (time.time(), found); REGION_INFO.update(source=source, error="")
            record(found); _last_err, _fails = "", 0
        except Exception as exc:
            msg = str(exc)[:300]
            if msg != _last_err: print("[flight data]", msg, flush=True); _last_err = msg
            with TILE_LOCK: REGION_INFO["error"] = "Flight data unavailable: " + msg
            _fails += 1; time.sleep(min(30, 3 * 2 ** (_fails - 1)))  # 3s, 6s, 12s ... up to 30s
        time.sleep(TILE_PAUSE_SECONDS)
REGION_KEYS = ("hex", "call", "type", "cat", "alt", "ground", "gs", "trk", "vs", "lat", "lon")
def region_snapshot():
    now = time.time()
    south, west, north, east = VIEW
    if view_radius_nm()[2] <= TILE_NM:
        max_age, wanted = LOCAL_MAX_AGE_SECONDS, [0]
        with TILE_LOCK: states, info = ([(LOCAL["t"], LOCAL["ac"])] if LOCAL["t"] else []), dict(REGION_INFO)
        ready = sum(1 for t, _ in states if now-t <= max_age); fetching = wanted
    else:
        wanted = view_tiles(); fetching = wanted[:MAX_VIEW_TILES]
        max_age = max(TILE_MAX_AGE_SECONDS, 2 * len(fetching) * (MIN_GAP_SECONDS + TILE_PAUSE_SECONDS))
        with TILE_LOCK: tiles, info = {i: TILE_STATE[i] for i in wanted if i in TILE_STATE}, dict(REGION_INFO)
        states, ready = list(tiles.values()), sum(1 for i in fetching if i in tiles and now-tiles[i][0] <= max_age)
    best = {}
    for fetched, aircraft in states:
        if now-fetched > max_age: continue
        for a in aircraft:
            if not (south <= a["lat"] <= north and west <= a["lon"] <= east): continue
            age, cur = now-fetched+a.get("seen", 0), best.get(a["hex"])
            if cur is None or age < cur[0]: best[a["hex"]] = (age, a)
    out = []
    for _, a in best.values():
        slim = {k: a[k] for k in REGION_KEYS}; slim["lat"], slim["lon"] = round(slim["lat"], 4), round(slim["lon"], 4)
        for k in ("gs", "vs", "trk"):
            if isinstance(slim[k], float): slim[k] = round(slim[k])
        out.append(slim)
    return {"source": info["source"], "error": info["error"], "time": int(now), "tiles_ready": ready, "tiles_total": len(fetching), "tiles_wanted": len(wanted), "aircraft": out}


def get_track(query):
    q = re.sub(r"[^A-Za-z0-9]", "", query).upper()
    if not q: return {"source": None, "time": int(time.time()), "aircraft": None, "trail": []}
    is_hex = re.fullmatch(r"[0-9A-F]{6}", q) is not None
    aircraft, source = [], None
    try:
        if is_hex: aircraft, source = community(f"/hex/{q.lower()}")
        if not aircraft: aircraft, source = community(f"/callsign/{q}")
    except Exception:
        if not is_hex: raise
        aircraft, source = opensky_hex(q.lower()), "OpenSky"
    found = aircraft[0] if aircraft else None
    route, pending = None, False
    if found:
        record([found])
        if re.fullmatch(r"[0-9a-f]{6}", found["hex"]):
            info, known = ext_get("ac", found["hex"], priority=True); pending |= not known
            if info: remember_details(found["hex"], info); fill_details(found)
        if CALLSIGN_RE.fullmatch(found["call"]):
            route, known = ext_get("rt", found["call"], priority=True); pending |= not known
    return {"source": source, "time": int(time.time()), "aircraft": found, "matches": len(aircraft),
            "trail": trail_for(found["hex"]) if found else [], "route": route, "pending": pending}

_cache, _cache_lock = {}, threading.Lock()
def cached(key, fn):
    with _cache_lock:
        now = time.time()
        for k in [k for k, (t, _) in _cache.items() if now-t > 60]: del _cache[k]
        hit = _cache.get(key)
        if hit and now-hit[0] < CACHE_SECONDS: return hit[1]
        value = fn(); _cache[key] = (time.time(), value); return value

PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Overhead</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Barlow+Semi+Condensed:wght@400;500;600&display=swap"><link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css"><style>
:root{--ink:#0b1117;--panel:#111a22;--line:#22323f;--text:#dce7ef;--muted:#7d91a1;--accent:#ffb347;--ok:#5fd0a0;--bad:#ff7a6b;font-family:"Barlow Semi Condensed","Arial Narrow",system-ui,sans-serif;font-size:16px}@media(min-width:2200px){:root{font-size:22px}}*{box-sizing:border-box}html,body{height:100%;margin:0;background:var(--ink);color:var(--text)}body{display:grid;grid-template-rows:auto 1fr;font-variant-numeric:tabular-nums}header{display:flex;flex-wrap:wrap;gap:.75rem 1.5rem;align-items:center;padding:.6rem 1rem;border-bottom:1px solid var(--line);background:var(--panel)}h1{font-size:1.25rem;font-weight:600;margin:0;letter-spacing:.01em}form{display:flex;gap:.5rem;flex:1;min-width:16rem;max-width:30rem}input[type=text]{flex:1;min-width:0;padding:.45rem .7rem;border:1px solid var(--line);border-radius:.35rem;background:var(--ink);color:var(--text);font:inherit}input[type=text]::placeholder{color:var(--muted)}button{padding:.45rem .9rem;border:1px solid var(--line);border-radius:.35rem;background:#182530;color:var(--text);font:inherit;cursor:pointer}button:hover{border-color:var(--muted)}button.primary{background:var(--accent);border-color:var(--accent);color:#1a1205;font-weight:600}:focus-visible{outline:2px solid var(--accent);outline-offset:2px}label.opt{display:flex;gap:.4rem;align-items:center;color:var(--muted);font-size:.95rem;cursor:pointer}#status{margin-left:auto;display:flex;flex-wrap:wrap;gap:.3rem 1.2rem;color:var(--muted);font-size:.95rem}#status .err{color:var(--bad)}main{display:grid;grid-template-columns:1fr 24rem;min-height:0}#map{min-height:0;background:var(--ink)}aside{border-left:1px solid var(--line);background:var(--panel);overflow:auto;min-height:0}@media(max-width:800px){main{grid-template-columns:1fr;grid-template-rows:60vh auto}aside{border-left:0;border-top:1px solid var(--line)}#status{margin-left:0}}.leaflet-container{background:var(--ink);font-family:inherit}.leaflet-tooltip{background:var(--panel);color:var(--text);border:1px solid var(--line);box-shadow:none;font-weight:500}.leaflet-tooltip-top:before{border-top-color:var(--line)}.leaflet-control-attribution{background:rgba(11,17,23,.7)!important;color:var(--muted)!important}.leaflet-control-attribution a{color:var(--muted)!important}.ac{position:absolute}.ac svg{width:100%;height:100%;fill:var(--c,#9ab);stroke:var(--ink);stroke-width:.9;filter:drop-shadow(0 0 3px rgba(0,0,0,.7));transition:transform .6s linear}.ac.sel:after{content:"";position:absolute;inset:-5px;border:2px solid #e8590c;border-radius:50%}#track{padding:1rem}#photo{padding:0 1rem 1rem}#photo img{display:block;width:100%;height:auto;border-radius:.35rem;border:1px solid var(--line)}#photo .credit{margin:.4rem 0 0;color:var(--muted);font-size:.85rem}#photo a{color:var(--muted)}.note{margin:.5rem 0 0;color:var(--muted);font-size:.9rem}#track h2{margin:0;font-size:2rem;line-height:1.05;font-weight:600;letter-spacing:.01em}#track .kind{margin:.5rem 0 0;font-size:1.35rem;font-weight:500}#track .sub{margin:.25rem 0 .8rem;color:var(--muted)}#track .phase{display:inline-block;padding:.1rem .6rem;border-radius:99px;background:var(--accent);color:#1a1205;font-weight:600;font-size:.95rem}#track dl{display:grid;grid-template-columns:1fr 1fr;gap:.7rem 1rem;margin:1rem 0 .9rem}#track dt{color:var(--muted);font-size:.85rem}#track dd{margin:0;font-size:1.3rem;font-weight:500}#track .wait{color:var(--muted);margin:.6rem 0 .9rem}.route{margin:.9rem 0 .2rem}.route .codes{display:flex;align-items:center;gap:.7rem;font-size:2.2rem;font-weight:600;line-height:1}.route .codes i{font-style:normal;color:var(--accent)}.route .cities{display:flex;justify-content:space-between;gap:1rem;margin-top:.3rem;color:var(--muted);font-size:1rem}.hint{color:var(--muted);margin:0}
</style></head><body><header><h1>Overhead</h1><form id="search" autocomplete="off"><input id="q" type="text" placeholder="Track a flight: callsign or hex (e.g. JBU123)" aria-label="Callsign or hex code"><button class="primary" type="submit">Track</button></form><label class="opt"><input id="ground" type="checkbox"> Show aircraft on the ground</label><div id="status" aria-live="polite"></div></header>
<main><div id="map" role="application" aria-label="Flight map"></div><aside><section id="track"></section><section id="photo"></section></aside></main><script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script><script>
const HOME=[__LAT__,__LON__],START_MI=__START_MI__,POLL_MS=4000,PLANE_ZOOM=7;
const ICONS={jet:'<svg viewBox="0 0 24 24"><path d="M12 1.5l2.1 7.2 8.4 4.3v2.3l-8.4-2.3-.6 5.1 2.6 2.1v1.6L12 21.2l-4.1 1.1v-1.6l2.6-2.1-.6-5.1-8.4 2.3v-2.3l8.4-4.3z"/></svg>',prop:'<svg viewBox="0 0 24 24"><path d="M12 3 14 9l7 3v2l-7-1.5-.5 5 2.5 2v1.5L12 20l-4 1v-1.5l2.5-2L10 12.5 3 14v-2l7-3z"/><circle cx="12" cy="3" r="1.5"/></svg>',heli:'<svg viewBox="0 0 24 24"><path d="M3 8h18v1H3zm9-4v4h1V4zm-5 5h10l2 5h-3l-2-2h-4l-2 2H5zM7 19h10v1H7zm4-6v4h2v-4z"/></svg>',unknown:'<svg viewBox="0 0 24 24"><path d="M12 1.5l2.1 7.2 8.4 4.3v2.3l-8.4-2.3-.6 5.1 2.6 2.1v1.6L12 21.2l-4.1 1.1v-1.6l2.6-2.1-.6-5.1-8.4 2.3v-2.3l8.4-4.3z"/></svg>'};
const TYPES={B712:'Boeing 717-200',B731:'Boeing 737-100',B733:'Boeing 737-300',B734:'Boeing 737-400',B735:'Boeing 737-500',B736:'Boeing 737-600',B737:'Boeing 737-700',B738:'Boeing 737-800',B739:'Boeing 737-900',B37M:'Boeing 737 MAX 7',B38M:'Boeing 737 MAX 8',B39M:'Boeing 737 MAX 9',B3XM:'Boeing 737 MAX 10',B744:'Boeing 747-400',B748:'Boeing 747-8',B752:'Boeing 757-200',B753:'Boeing 757-300',B762:'Boeing 767-200',B763:'Boeing 767-300',B764:'Boeing 767-400',B772:'Boeing 777-200',B77L:'Boeing 777-200LR',B773:'Boeing 777-300',B77W:'Boeing 777-300ER',B788:'Boeing 787-8 Dreamliner',B789:'Boeing 787-9 Dreamliner',B78X:'Boeing 787-10 Dreamliner',A318:'Airbus A318',A319:'Airbus A319',A320:'Airbus A320',A321:'Airbus A321',A19N:'Airbus A319neo',A20N:'Airbus A320neo',A21N:'Airbus A321neo',A306:'Airbus A300-600',A310:'Airbus A310',A332:'Airbus A330-200',A333:'Airbus A330-300',A339:'Airbus A330-900neo',A343:'Airbus A340-300',A346:'Airbus A340-600',A359:'Airbus A350-900',A35K:'Airbus A350-1000',A388:'Airbus A380-800',BCS1:'Airbus A220-100',BCS3:'Airbus A220-300',E135:'Embraer ERJ-135',E145:'Embraer ERJ-145',E170:'Embraer 170',E75L:'Embraer 175',E75S:'Embraer 175',E190:'Embraer 190',E195:'Embraer 195',E290:'Embraer E190-E2',E295:'Embraer E195-E2',CRJ2:'Bombardier CRJ-200',CRJ7:'Bombardier CRJ-700',CRJ9:'Bombardier CRJ-900',CRJX:'Bombardier CRJ-1000',DH8A:'Dash 8-100',DH8B:'Dash 8-200',DH8C:'Dash 8-300',DH8D:'Dash 8 Q400',AT43:'ATR 42',AT45:'ATR 42-500',AT72:'ATR 72',AT76:'ATR 72-600',SF34:'Saab 340',J328:'Fairchild Dornier 328',B190:'Beechcraft 1900',C150:'Cessna 150',C152:'Cessna 152',C172:'Cessna 172 Skyhawk',C177:'Cessna 177 Cardinal',C182:'Cessna 182 Skylane',C206:'Cessna 206',C208:'Cessna 208 Caravan',C210:'Cessna 210 Centurion',C310:'Cessna 310',C340:'Cessna 340',C402:'Cessna 402',C421:'Cessna 421',C441:'Cessna 441 Conquest',C25A:'Cessna Citation CJ2',C25B:'Cessna Citation CJ3',C25C:'Cessna Citation CJ4',C510:'Cessna Citation Mustang',C525:'Cessna Citation CJ1',C550:'Cessna Citation II',C560:'Cessna Citation V',C56X:'Cessna Citation Excel',C680:'Cessna Citation Sovereign',C700:'Cessna Citation Longitude',C750:'Cessna Citation X',PA28:'Piper PA-28 Cherokee',PA32:'Piper PA-32 Saratoga',PA34:'Piper PA-34 Seneca',PA44:'Piper PA-44 Seminole',PA46:'Piper PA-46 Malibu',P28A:'Piper Cherokee',P28R:'Piper Arrow',P32R:'Piper Lance',BE20:'Beechcraft King Air 200',BE35:'Beechcraft Bonanza',BE36:'Beechcraft Bonanza A36',BE58:'Beechcraft Baron 58',BE9L:'Beechcraft King Air 90',BE10:'Beechcraft King Air 100',B350:'Beechcraft King Air 350',SR20:'Cirrus SR20',SR22:'Cirrus SR22',SF50:'Cirrus Vision Jet',PC12:'Pilatus PC-12',PC24:'Pilatus PC-24',TBM7:'Daher TBM 700',TBM8:'Daher TBM 850',TBM9:'Daher TBM 900',GLF4:'Gulfstream IV',GLF5:'Gulfstream V',GLF6:'Gulfstream G650',GLEX:'Bombardier Global Express',CL30:'Bombardier Challenger 300',CL35:'Bombardier Challenger 350',CL60:'Bombardier Challenger 600',FA50:'Dassault Falcon 50',FA7X:'Dassault Falcon 7X',F900:'Dassault Falcon 900',F2TH:'Dassault Falcon 2000',E50P:'Embraer Phenom 100',E55P:'Embraer Phenom 300',LJ35:'Learjet 35',LJ45:'Learjet 45',LJ60:'Learjet 60',H25B:'Hawker 800',R44:'Robinson R44',R22:'Robinson R22',EC35:'Airbus H135',EC45:'Airbus H145',B06:'Bell 206 JetRanger',B407:'Bell 407',B429:'Bell 429',S76:'Sikorsky S-76',C130:'Lockheed C-130 Hercules',C17:'Boeing C-17 Globemaster III',K35R:'Boeing KC-135 Stratotanker',KC10:'McDonnell Douglas KC-10 Extender',E3CF:'Boeing E-3 Sentry',P8:'Boeing P-8 Poseidon'};
const $=s=>document.querySelector(s),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),tc=s=>String(s||'').toLowerCase().replace(/\b[a-z]/g,c=>c.toUpperCase());
const st={region:[],source:'',updated:0,error:'',ready:0,total:0,q:'',label:'',trackAc:null,follow:false};let byHex=new Map(),markers=new Map(),routes=new Map(),details=new Map(),trackGeneration=0,trackSequence=0,lastTrackApplied=0;
function mergeAircraft(old,a){if(!a)return old;if(!old||old.hex!==a.hex)old={};const out={...old,...a};for(const k of ['type','desc','reg','op','cat','model'])if(!a[k]&&old[k])out[k]=old[k];const d=details.get(a.hex)||{};for(const k of ['type','desc','reg','op','cat','model'])if(!out[k]&&d[k])out[k]=d[k];for(const k of ['type','desc','reg','op','cat','model'])if(out[k])d[k]=out[k];details.set(a.hex,d);return out}
const map=L.map('map',{preferCanvas:true,minZoom:2,maxBounds:[[-85.05,-180],[85.05,180]],maxBoundsViscosity:1});map.fitBounds(L.latLng(HOME).toBounds(START_MI*1609.34*2));map.attributionControl.addAttribution('Flight data: <a href="https://adsb.fi" target="_blank" rel="noopener">adsb.fi</a>, <a href="https://adsb.lol" target="_blank" rel="noopener">adsb.lol</a>');L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:18,noWrap:true,className:'basemap',attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);L.circleMarker(HOME,{radius:4,color:'#ffb347',fillColor:'#ffb347',fillOpacity:1,weight:1}).addTo(map).bindTooltip('Home');const trailLine=L.polyline([],{color:'#e8590c',weight:3,opacity:.9,interactive:false}).addTo(map);
function miles(lat,lon){const r=Math.PI/180,R=3958.8,a=Math.sin((lat-HOME[0])*r/2)**2+Math.cos(HOME[0]*r)*Math.cos(lat*r)*Math.sin((lon-HOME[1])*r/2)**2;return 2*R*Math.asin(Math.sqrt(a))}function color(a){if(a.ground)return'#6b7c89';const t=Math.min(Math.max((a.alt??0)/40000,0),1);return`hsl(${Math.round(35+160*t)} 85% 60%)`}function fmtAlt(a){return a.ground?'ground':a.alt==null?'n/a':a.alt>=18000?'FL'+Math.round(a.alt/100):a.alt.toLocaleString()+' ft'}function phase(a){return a.ground?'On the ground':a.vs>=500?'Climbing':a.vs<=-500?'Descending':a.alt==null?'Airborne':'Level'}const name=a=>a.call||a.hex.toUpperCase(),typeName=a=>TYPES[a.type]||(a.desc?tc(a.desc):'')||a.type||'Unknown aircraft type',isTracked=a=>st.trackAc&&st.trackAc.hex===a.hex;
function iconClass(a){const t=(a.type||'').toUpperCase(),c=(a.cat||'').toUpperCase();if(c==='A7'||/^(R22|R44|EC|B06|B407|B429|S76|H)/.test(t))return'heli';if(/^(C1[0-9]{2}|C20[0-9]|C21[0-9]|PA|BE|SR|PC12|TBM|DH8|AT[0-9]|SF34)/.test(t))return'prop';return t?'jet':'unknown'}function iconSize(a){const t=(a.type||'').toUpperCase(),c=(a.cat||'').toUpperCase();if(['A1','A2'].includes(c)||/^(C1[0-9]{2}|C20[0-9]|C21[0-9]|PA|BE|SR|R22|R44|B06|B407|PC12|TBM)/.test(t))return 18;if(['A4','A5','A6'].includes(c)||/^(B7|A3|A38|A39|C17|C130|KC|E3)/.test(t))return 30;return 24}function airportCity(a){return a.city||a.name||a.iata||a.icao||'Unknown city'}
function upsert(a,kind){let m=markers.get(a.hex),ic=iconClass(a),size=iconSize(a);if(m&&(m.kind!==kind||m.icon!==ic||m.size!==size)){map.removeLayer(m.layer);markers.delete(a.hex);m=null}if(!m){const hex=a.hex,layer=kind==='plane'?L.marker([a.lat,a.lon],{icon:L.divIcon({className:'ac',html:ICONS[ic],iconSize:[size,size],iconAnchor:[size/2,size/2]})}):L.circleMarker([a.lat,a.lon],{radius:3.5,weight:1,color:'#0b1117',fillOpacity:.95});layer.bindTooltip(()=>{const x=byHex.get(hex)||a;return esc(`${name(x)} ${typeName(x)} · ${fmtAlt(x)}`)},{direction:'top',offset:kind==='plane'?[0,-12]:[0,-4]});layer.on('click',()=>startTrack(hex));layer.addTo(map);m={kind,icon:ic,size,layer};markers.set(hex,m)}m.layer.setLatLng([a.lat,a.lon]);if(kind==='plane'){const el=m.layer.getElement();el.style.setProperty('--c',color(a));el.firstElementChild.style.transform=`rotate(${a.trk||0}deg)`;el.classList.toggle('sel',isTracked(a));m.layer.setZIndexOffset(isTracked(a)?1000:0)}else m.layer.setStyle({fillColor:color(a)})}
function visibleAircraft(){const out=new Map();for(const a of st.region)if($('#ground').checked||!a.ground)out.set(a.hex,a);if(st.trackAc)out.set(st.trackAc.hex,mergeAircraft(out.get(st.trackAc.hex),st.trackAc));return[...out.values()]}
function renderMap(){const bounds=map.getBounds().pad(.25),zoom=map.getZoom()>=PLANE_ZOOM,keep=new Set();for(const a of byHex.values()){const tr=isTracked(a);if(!tr&&!bounds.contains([a.lat,a.lon]))continue;upsert(a,(tr||zoom)?'plane':'dot');keep.add(a.hex)}for(const[hex,m]of markers)if(!keep.has(hex)){map.removeLayer(m.layer);markers.delete(hex)}}
function title(a,r){const m=/^[A-Z]{3}(\d{1,4}[A-Z]{0,2})$/.exec(a.call||'');return r&&r.airline&&m?`${r.airline} ${m[1].replace(/^0+(?=\d)/,'')}`:name(a)}
/*geo*/const NM=3440.065,rad=d=>d*Math.PI/180,angDiff=(a,b)=>{const d=Math.abs(a-b)%360;return d>180?360-d:d};
function gc(lat1,lon1,lat2,lon2){const a=Math.sin(rad(lat2-lat1)/2)**2+Math.cos(rad(lat1))*Math.cos(rad(lat2))*Math.sin(rad(lon2-lon1)/2)**2;return 2*NM*Math.asin(Math.min(1,Math.sqrt(a)))}
function bearing(lat1,lon1,lat2,lon2){const y=Math.sin(rad(lon2-lon1))*Math.cos(rad(lat2)),x=Math.cos(rad(lat1))*Math.sin(rad(lat2))-Math.sin(rad(lat1))*Math.cos(rad(lat2))*Math.cos(rad(lon2-lon1));return(Math.atan2(y,x)*180/Math.PI+360)%360}
function routeCheck(r,a){const O=r.origin,D=r.dest,total=gc(O.lat,O.lon,D.lat,D.lon),dO=gc(O.lat,O.lon,a.lat,a.lon),dD=gc(a.lat,a.lon,D.lat,D.lon);if(dO+dD-total>40+.12*total)return{ok:false};if(!a.ground&&a.gs!=null&&a.gs>=80&&a.trk!=null&&Math.min(dO,dD)>=40){const toD=angDiff(a.trk,bearing(a.lat,a.lon,D.lat,D.lon)),toO=angDiff(a.trk,bearing(a.lat,a.lon,O.lat,O.lon));if(toD<=80&&toD<=toO)return{ok:true};if(toO<=80)return{ok:true,reversed:true};return{ok:false}}return{ok:true}}/*endgeo*/
const photos=new Map();let photoKey='';
async function loadPhoto(hex){const p=photos.get(hex);if(p&&(p.busy||(p.done&&(p.photo||Date.now()<p.retryAt))))return;photos.set(hex,{...p,busy:true});let photo=null,err='';try{const r=await fetch('https://api.planespotters.net/pub/photos/hex/'+hex.toUpperCase()),d=await r.json().catch(()=>({}));if(!r.ok||d.error)throw Error(d.error||'HTTP '+r.status);const ph=(d.photos||[])[0],pic=ph&&(ph.thumbnail_large||ph.thumbnail)||{};if(ph&&String(pic.src||'').startsWith('https://')&&String(ph.link||'').startsWith('https://'))photo={src:pic.src,link:ph.link,photographer:ph.photographer||'Unknown'}}catch(e){err=String(e.message||e);console.warn('Photo lookup failed:',err)}photos.set(hex,{done:true,photo,err,retryAt:Date.now()+(err?30000:120000)});renderPhoto()}
function renderPhoto(){const box=$('#photo'),a=st.trackAc,p=a&&photos.get(a.hex),key=a?a.hex+':'+(p&&p.done?(p.photo?p.photo.src:p.err?'err':'none'):'wait'):'';if(key===photoKey)return;photoKey=key;if(!a){box.innerHTML='';return}if(!p||!p.done){box.innerHTML='<p class="hint">Looking for a photo…</p>';return}if(!p.photo){box.innerHTML=p.err?`<p class="hint">Couldn’t load a photo (${esc(p.err)}). Will retry.</p>`:'<p class="hint">No photo on file for this aircraft.</p>';return}const ph=p.photo;box.innerHTML=`<a href="${esc(ph.link)}" target="_blank"><img src="${esc(ph.src)}" alt="${esc(typeName(a))}"></a><p class="credit">Photo: ${esc(ph.photographer)} · <a href="${esc(ph.link)}" target="_blank">Planespotters.net</a></p>`}
function renderTrack(){const box=$('#track');if(!st.q){box.innerHTML='<p class="hint">Click a plane on the map, or enter a callsign above, to see its flight details here.</p>';return}const a=st.trackAc;if(!a){box.innerHTML=`<h2>${esc(st.label)}</h2><p class="wait">Not seen yet. Checking every few seconds; it will appear when it is airborne and in range of a receiver.</p><button id="stop">Stop tracking</button>`;return}const raw=routes.get(a.call),code=x=>x.iata||x.icao,chk=raw&&raw.origin&&raw.dest?routeCheck(raw,a):null,route=chk&&chk.ok?(chk.reversed?{...raw,origin:raw.dest,dest:raw.origin}:raw):null,routeHtml=route?`<div class="route"><div class="codes"><span>${esc(code(route.origin))}</span><i>→</i><span>${esc(code(route.dest))}</span></div><div class="cities"><span>${esc(airportCity(route.origin))}</span><span>${esc(airportCity(route.dest))}</span></div></div>${chk.reversed?'<p class="note">Direction inferred from heading</p>':''}`:(chk?`<p class="note">The database lists ${esc(code(raw.origin))} → ${esc(code(raw.dest))} for this flight number, but that doesn't fit where this plane is, so the route is hidden.</p>`:'');box.innerHTML=`<h2>${esc(title(a,raw))}</h2>${routeHtml}<p class="kind">${esc(typeName(a))}</p><p class="sub">${esc([a.reg,a.type,tc(a.op),a.hex.toUpperCase()].filter(Boolean).join('  '))}</p><span class="phase">${phase(a)}</span><dl><div><dt>Altitude</dt><dd>${esc(fmtAlt(a))}</dd></div><div><dt>Ground speed</dt><dd>${a.gs!=null?Math.round(a.gs)+' kt':'n/a'}</dd></div><div><dt>Vertical rate</dt><dd>${a.vs!=null?Math.round(a.vs).toLocaleString()+' fpm':'n/a'}</dd></div><div><dt>Heading</dt><dd>${a.trk!=null?Math.round(a.trk)+'°':'n/a'}</dd></div><div><dt>From home</dt><dd>${Math.round(miles(a.lat,a.lon)).toLocaleString()} mi</dd></div><div><dt>Position age</dt><dd>${Math.round(a.seen||0)} s</dd></div></dl><label class="opt"><input id="follow" type="checkbox" ${st.follow?'checked':''}> Keep it centered</label><p><button id="stop">Stop tracking</button></p>`}
function renderStatus(){if(st.error){$('#status').innerHTML=`<span class="err">${esc(st.error)}</span>`;return}if(!st.source){$('#status').innerHTML='<span>Loading…</span>';return}const t=new Date(st.updated*1000).toLocaleTimeString();$('#status').innerHTML=`<span>Source: ${esc(st.source)}</span><span>${st.region.length.toLocaleString()} aircraft</span>`+(st.ready<st.total?`<span>Loading area: ${st.ready} of ${st.total} sections</span>`:'')+(st.wanted>st.total?`<span>Zoom in to load more (${st.total} of ${st.wanted} sections in view)</span>`:'')+`<span>Updated ${esc(t)}</span>`}
function render(){const list=visibleAircraft();byHex=new Map(list.map(a=>[a.hex,a]));renderMap();renderTrack();renderPhoto();renderStatus()}
async function getJSON(url){const r=await fetch(url,{cache:'no-store'}),d=await r.json();if(!r.ok)throw Error(d.error||'Request failed');return d}
let regionSeq=0;function viewParam(){const b=map.getBounds().pad(.25);return[b.getSouth(),b.getWest(),b.getNorth(),b.getEast()].map(x=>x.toFixed(3)).join(',')}
async function loadRegion(){const seq=++regionSeq;try{const d=await getJSON('/api/region?b='+viewParam());if(seq!==regionSeq)return;const old=new Map(st.region.map(a=>[a.hex,a]));st.region=d.aircraft.map(a=>mergeAircraft(old.get(a.hex),a));st.source=d.source;st.updated=d.time;st.ready=d.tiles_ready;st.total=d.tiles_total;st.wanted=d.tiles_wanted;st.error=d.error&&!d.aircraft.length?d.error:''}catch(e){st.error="Can't reach the Pi. Retrying…"}}
async function loadRoutes(){const bb=map.getBounds(),calls=[...new Set(visibleAircraft().filter(a=>bb.contains([a.lat,a.lon])).map(a=>a.call).filter(c=>/^[A-Z]{3}\d{1,4}[A-Z]{0,2}$/.test(c)))].slice(0,40);if(!calls.length)return;try{const d=await getJSON('/api/routes?c='+encodeURIComponent(calls.join(',')));for(const[c,r]of Object.entries(d.routes||{}))routes.set(c,r)}catch(e){}}
async function loadTrack(){const q=st.q;if(!q)return;const gen=trackGeneration,seq=++trackSequence;try{const d=await getJSON('/api/track?q='+encodeURIComponent(q));if(gen!==trackGeneration||q!==st.q||seq<lastTrackApplied)return;lastTrackApplied=seq;if(d.aircraft){const candidate=mergeAircraft(st.region.find(x=>x.hex===d.aircraft.hex),d.aircraft);st.trackAc=mergeAircraft(st.trackAc,candidate);if(d.route)routes.set(st.trackAc.call,d.route);st.q=st.trackAc.hex;loadPhoto(st.trackAc.hex);if(st.follow)map.panTo([st.trackAc.lat,st.trackAc.lon],{animate:true})}else if(!st.trackAc)st.trackAc=null;trailLine.setLatLngs(d.trail||[])}catch(e){}}
let retryTimer;async function tick(){if(document.hidden)return;await Promise.all([loadRegion(),loadTrack()]);await loadRoutes();render();clearTimeout(retryTimer);if(st.error||st.ready<st.total||!st.region.length)retryTimer=setTimeout(tick,1500)}
function startTrack(q,lbl){trackGeneration++;lastTrackApplied=0;const known=st.region.find(a=>a.hex===q);st.q=q;st.label=lbl||(known?name(known):q.toUpperCase());st.trackAc=known?mergeAircraft(null,known):null;trailLine.setLatLngs([]);render();loadTrack().then(render)}function stopTrack(){trackGeneration++;st.q='';st.trackAc=null;trailLine.setLatLngs([]);render()}
$('#search').addEventListener('submit',e=>{e.preventDefault();const q=$('#q').value.trim();if(q)startTrack(q,q.toUpperCase());else stopTrack()});$('#ground').addEventListener('change',render);$('#track').addEventListener('click',e=>{if(e.target.id==='stop')stopTrack()});$('#track').addEventListener('change',e=>{if(e.target.id==='follow'){st.follow=e.target.checked;if(st.follow&&st.trackAc)map.panTo([st.trackAc.lat,st.trackAc.lon],{animate:true})}});let moveTimer;map.on('moveend zoomend',()=>{renderMap();clearTimeout(moveTimer);moveTimer=setTimeout(()=>loadRegion().then(render),400)});document.addEventListener('visibilitychange',()=>{if(!document.hidden)tick()});tick();setInterval(tick,POLL_MS);
</script></body></html>'''

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def send_body(self, status, content_type, body):
        data=body.encode('utf-8');self.send_response(status);self.send_header('Content-Type',content_type);self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data)
    def send_json(self,status,obj): self.send_body(status,'application/json',json.dumps(obj,separators=(',',':')))
    def do_GET(self):
        url=urlparse(self.path)
        try:
            if url.path=='/':
                touch();page=PAGE.replace('__LAT__',str(HOME_LAT)).replace('__LON__',str(HOME_LON)).replace('__START_MI__',str(START_MI));self.send_body(200,'text/html; charset=utf-8',page)
            elif url.path=='/api/region':
                touch();b=parse_qs(url.query).get('b',[''])[0]
                if b:set_view(b)
                self.send_json(200,region_snapshot())
            elif url.path=='/api/routes':
                touch();wanted=parse_qs(url.query).get('c',[''])[0].upper().split(',');out={}
                for c in [c for c in wanted if CALLSIGN_RE.fullmatch(c)][:40]:
                    value,known=ext_get('rt',c)
                    if known:out[c]=value
                self.send_json(200,{'routes':out})
            elif url.path=='/api/track':
                touch();q=parse_qs(url.query).get('q',[''])[0][:20];self.send_json(200,cached('track:'+q.upper(),lambda:get_track(q)))
            else:self.send_json(404,{'error':'not found'})
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception as exc:self.send_json(502,{'error':str(exc)})

if __name__=='__main__':
    threading.Thread(target=region_worker,daemon=True).start();threading.Thread(target=ext_worker,daemon=True).start()
    server=ThreadingHTTPServer(('0.0.0.0',PORT),Handler);print(f'Overhead is running: {len(TILES)} map sections cover the world; the ones in view (up to {MAX_VIEW_TILES}) are kept fresh.');print(f'Open http://localhost:{PORT} (or this Pi address). Ctrl+C to stop.')
    try:server.serve_forever()
    except KeyboardInterrupt:print('\nStopped.')
