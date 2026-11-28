#!/usr/bin/env python3
"""Overhead: a regional flight tracker map for a Raspberry Pi."""
import json, math, re, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME_LAT, HOME_LON = 44.4759, -73.2121
RADIUS_MI, PORT = 1000, 8080
TILE_NM, TILE_SPACING_NM = 250, 420
TILE_PAUSE_SECONDS, TILE_MAX_AGE_SECONDS = .6, 150
VIEW_TIMEOUT_SECONDS, CACHE_SECONDS, MIN_GAP_SECONDS = 45, 3.0, 1.1
USER_AGENT = "pi-flight-tracker/1.1"
SOURCES = [("airplanes.live", "https://api.airplanes.live/v2"), ("adsb.lol", "https://api.adsb.lol/v2")]
ADSBDB, EXT_PAUSE_SECONDS = "https://api.adsbdb.com/v0", 1.5
CALLSIGN_RE = re.compile(r"^[A-Z]{3}\d{1,4}[A-Z]{0,2}$")
RADIUS_NM = RADIUS_MI / 1.15078


def miles(lat1, lon1, lat2, lon2):
    r = math.pi / 180
    a = math.sin((lat2-lat1)*r/2)**2 + math.cos(lat1*r)*math.cos(lat2*r)*math.sin((lon2-lon1)*r/2)**2
    return 2 * 3958.8 * math.asin(math.sqrt(a))


_upstream_lock, _last_by_host = threading.Lock(), {}
def http_json(url):
    host = urlparse(url).netloc
    with _upstream_lock:
        wait = MIN_GAP_SECONDS - (time.time() - _last_by_host.get(host, 0))
        if wait > 0: time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=8) as resp: return json.load(resp)
        finally: _last_by_host[host] = time.time()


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
def community(path):
    error = None
    for name, base in SOURCES:
        try:
            out = [normalize(a) for a in (http_json(base + path).get("ac") or [])]
            return [fill_details(a) for a in out if a], name
        except Exception as exc: error = exc
    raise RuntimeError(f"all community sources failed: {error}")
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
    step, tiles = TILE_SPACING_NM, []
    rows = int(RADIUS_NM/(step*.866))+2
    for j in range(-rows, rows+1):
        y = j*step*math.sqrt(3)/2
        for i in range(-rows, rows+1):
            x = step*(i+(.5 if j%2 else 0))
            if math.hypot(x, y) <= RADIUS_NM+150:
                lat = HOME_LAT+y/60
                tiles.append((round(lat, 4), round(HOME_LON+x/(60*math.cos(math.radians(lat))), 4)))
    return sorted(tiles, key=lambda t: miles(HOME_LAT, HOME_LON, *t))
TILES, TILE_STATE, TILE_LOCK = make_tiles(), {}, threading.Lock()
REGION_INFO, _last_view = {"source": "", "error": ""}, 0.0
def touch():
    global _last_view
    _last_view = time.time()
def region_worker():
    idx = 0
    while True:
        if time.time()-_last_view > VIEW_TIMEOUT_SECONDS: time.sleep(1); continue
        lat, lon = TILES[idx]
        try:
            found, source = community(f"/point/{lat}/{lon}/{TILE_NM}")
            inside = [a for a in found if miles(HOME_LAT, HOME_LON, a["lat"], a["lon"]) <= RADIUS_MI]
            with TILE_LOCK: TILE_STATE[idx] = (time.time(), inside); REGION_INFO.update(source=source, error="")
            record(inside)
        except Exception:
            with TILE_LOCK: REGION_INFO["error"] = "Flight data unavailable. Retrying..."
            time.sleep(5)
        idx = (idx+1) % len(TILES); time.sleep(TILE_PAUSE_SECONDS)
REGION_KEYS = ("hex", "call", "type", "cat", "alt", "ground", "gs", "trk", "vs", "lat", "lon")
def region_snapshot():
    now = time.time()
    with TILE_LOCK: items, info = list(TILE_STATE.values()), dict(REGION_INFO)
    best, ready = {}, 0
    for fetched, aircraft in items:
        if now-fetched > TILE_MAX_AGE_SECONDS: continue
        ready += 1
        for a in aircraft:
            age, cur = now-fetched+a.get("seen", 0), best.get(a["hex"])
            if cur is None or age < cur[0]: best[a["hex"]] = (age, a)
    out = []
    for _, a in best.values():
        slim = {k: a[k] for k in REGION_KEYS}; slim["lat"], slim["lon"] = round(slim["lat"], 4), round(slim["lon"], 4)
        for k in ("gs", "vs", "trk"):
            if isinstance(slim[k], float): slim[k] = round(slim[k])
        out.append(slim)
    return {"source": info["source"], "error": info["error"], "time": int(now), "tiles_ready": ready, "tiles_total": len(TILES), "aircraft": out}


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
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css"><style>
:root{--ink:#0b1117;--panel:#111a22;--line:#22323f;--text:#dce7ef;--muted:#7d91a1;--accent:#ffb347;font:16px system-ui,sans-serif}*{box-sizing:border-box}html,body{height:100%;margin:0;background:var(--ink);color:var(--text)}body{display:grid;grid-template-rows:auto 1fr}header{display:flex;flex-wrap:wrap;gap:.8rem;align-items:center;padding:.7rem 1rem;background:var(--panel)}h1{font-size:1.2rem;margin:0}form{display:flex;gap:.5rem;flex:1;max-width:30rem}input,button{padding:.45rem;background:var(--ink);color:var(--text);border:1px solid var(--line);border-radius:.3rem;font:inherit}input{flex:1;min-width:0}button{cursor:pointer}button.primary{background:var(--accent);color:#1a1205}label{color:var(--muted)}#status{margin-left:auto;color:var(--muted)}main{display:grid;grid-template-columns:1fr 24rem;min-height:0}#map{min-height:0}aside{background:var(--panel);overflow:auto}#track{padding:1rem;border-bottom:1px solid var(--line)}#track h2{margin:0}#track .kind{font-size:1.2rem}.leaflet-container{background:var(--ink)}.basemap{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9)}.leaflet-tooltip{background:var(--panel);color:var(--text);border-color:var(--line)}.ac{position:absolute}.ac svg{width:100%;height:100%;fill:var(--c,#9ab);stroke:#111;stroke-width:1;filter:drop-shadow(0 0 3px #000)}.ac.sel:after{content:"";position:absolute;inset:-5px;border:2px solid var(--accent);border-radius:50%}#list{width:100%;border-collapse:collapse}#list caption{text-align:left;padding:.8rem;color:var(--muted)}#list th{color:var(--muted);font-weight:400;position:sticky;top:0;background:var(--panel)}#list td,#list th{padding:.4rem;border-bottom:1px solid var(--line);text-align:left}#list tr{cursor:pointer}#list tr.sel{background:#1d2a35}@media(max-width:800px){main{grid-template-columns:1fr;grid-template-rows:60vh auto}}
</style></head><body><header><h1>Overhead</h1><form id="search"><input id="q" placeholder="Track a flight: callsign or hex (e.g. JBU123)" aria-label="Callsign or hex"><button class="primary">Track</button></form><label><input id="ground" type="checkbox"> Show aircraft on ground</label><span id="status">Loading…</span></header>
<main><div id="map" role="application" aria-label="Flight map"></div><aside><section id="track" hidden></section><table id="list"></table></aside></main><script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script><script>
const HOME=[__LAT__,__LON__],RADIUS_MI=__RADIUS_MI__,POLL_MS=6000,PLANE_ZOOM=7,LIST_MAX=100;
const ICONS={jet:'<svg viewBox="0 0 24 24"><path d="M12 1.5l2.1 7.2 8.4 4.3v2.3l-8.4-2.3-.6 5.1 2.6 2.1v1.6L12 21.2l-4.1 1.1v-1.6l2.6-2.1-.6-5.1-8.4 2.3v-2.3l8.4-4.3z"/></svg>',prop:'<svg viewBox="0 0 24 24"><path d="M12 3 14 9l7 3v2l-7-1.5-.5 5 2.5 2v1.5L12 20l-4 1v-1.5l2.5-2L10 12.5 3 14v-2l7-3z"/><circle cx="12" cy="3" r="1.5"/></svg>',heli:'<svg viewBox="0 0 24 24"><path d="M3 8h18v1H3zm9-4v4h1V4zm-5 5h10l2 5h-3l-2-2h-4l-2 2H5zM7 19h10v1H7zm4-6v4h2v-4z"/></svg>',unknown:'<svg viewBox="0 0 24 24"><path d="M12 1.5l2.1 7.2 8.4 4.3v2.3l-8.4-2.3-.6 5.1 2.6 2.1v1.6L12 21.2l-4.1 1.1v-1.6l2.6-2.1-.6-5.1-8.4 2.3v-2.3l8.4-4.3z"/></svg>'};
const TYPES={B738:'Boeing 737-800',B739:'Boeing 737-900',B38M:'Boeing 737 MAX 8',B77W:'Boeing 777-300ER',B788:'Boeing 787-8',A320:'Airbus A320',A321:'Airbus A321',A20N:'Airbus A320neo',A21N:'Airbus A321neo',A359:'Airbus A350-900',BCS1:'Airbus A220-100',BCS3:'Airbus A220-300',E75L:'Embraer 175',E75S:'Embraer 175',E190:'Embraer 190',CRJ9:'Bombardier CRJ-900',DH8D:'Dash 8 Q400',C172:'Cessna 172 Skyhawk',C208:'Cessna 208 Caravan',PC12:'Pilatus PC-12',R44:'Robinson R44',R22:'Robinson R22',EC35:'Airbus H135',EC45:'Airbus H145',B06:'Bell 206',B407:'Bell 407'};
const $=s=>document.querySelector(s),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),tc=s=>String(s||'').toLowerCase().replace(/\b[a-z]/g,c=>c.toUpperCase());
const st={region:[],source:'',updated:0,error:'',ready:0,total:0,q:'',label:'',trackAc:null,follow:false};let byHex=new Map(),markers=new Map(),routes=new Map(),details=new Map(),trackGeneration=0,trackSequence=0,lastTrackApplied=0;
function mergeAircraft(old,a){if(!a)return old;if(!old||old.hex!==a.hex)old={};const out={...old,...a};for(const k of ['type','desc','reg','op','cat','model'])if(!a[k]&&old[k])out[k]=old[k];const d=details.get(a.hex)||{};for(const k of ['type','desc','reg','op','cat','model'])if(!out[k]&&d[k])out[k]=d[k];for(const k of ['type','desc','reg','op','cat','model'])if(out[k])d[k]=out[k];details.set(a.hex,d);return out}
const map=L.map('map');map.fitBounds(L.latLng(HOME).toBounds(RADIUS_MI*1609.34*2));L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:18,className:'basemap',attribution:'&copy; OpenStreetMap contributors'}).addTo(map);L.circle(HOME,{radius:RADIUS_MI*1609.34,color:'#3a5266',weight:1,dashArray:'6 6',fill:false,interactive:false}).addTo(map);L.circleMarker(HOME,{radius:4,color:'#ffb347',fillColor:'#ffb347',fillOpacity:1}).addTo(map).bindTooltip('Home');const trailLine=L.polyline([],{color:'#ffb347',weight:3,opacity:.9,interactive:false}).addTo(map),routeLayer=L.layerGroup().addTo(map);
function miles(lat,lon){const r=Math.PI/180,R=3958.8,a=Math.sin((lat-HOME[0])*r/2)**2+Math.cos(HOME[0]*r)*Math.cos(lat*r)*Math.sin((lon-HOME[1])*r/2)**2;return 2*R*Math.asin(Math.sqrt(a))}function color(a){if(a.ground)return'#6b7c89';const t=Math.min(Math.max((a.alt??0)/40000,0),1);return`hsl(${Math.round(35+160*t)} 85% 60%)`}function fmtAlt(a){return a.ground?'ground':a.alt==null?'n/a':a.alt>=18000?'FL'+Math.round(a.alt/100):a.alt.toLocaleString()+' ft'}function phase(a){return a.ground?'On the ground':a.vs>=500?'Climbing':a.vs<=-500?'Descending':a.alt==null?'Airborne':'Level'}const name=a=>a.call||a.hex.toUpperCase(),typeName=a=>TYPES[a.type]||(a.desc?tc(a.desc):'')||a.type||'Unknown aircraft type',isTracked=a=>st.trackAc&&st.trackAc.hex===a.hex;
function iconClass(a){const t=(a.type||'').toUpperCase(),c=(a.cat||'').toUpperCase();if(c==='A7'||/^(R22|R44|EC|B06|B407|B429|S76|H)/.test(t))return'heli';if(/^(C1[0-9]{2}|C20[0-9]|C21[0-9]|PA|BE|SR|PC12|TBM|DH8|AT[0-9]|SF34)/.test(t))return'prop';if(t)return'jet';return'unknown'}
function iconSize(a){const t=(a.type||'').toUpperCase(),c=(a.cat||'').toUpperCase();if(['A1','A2'].includes(c)||/^(C1[0-9]{2}|C20[0-9]|C21[0-9]|PA|BE|SR|R22|R44|B06|B407|PC12|TBM)/.test(t))return 18;if(['A4','A5','A6'].includes(c)||/^(B7|A3|A3[0-9]|A38|A39|C17|C130|KC|E3)/.test(t))return 30;return 24}
function airportCity(a){return a.city||a.name||a.iata||a.icao||'Unknown city'}
function upsert(a,kind){let m=markers.get(a.hex),ic=iconClass(a),size=iconSize(a);if(m&&(m.kind!==kind||m.icon!==ic||m.size!==size)){map.removeLayer(m.layer);markers.delete(a.hex);m=null}if(!m){const hex=a.hex,layer=kind==='plane'?L.marker([a.lat,a.lon],{icon:L.divIcon({className:'ac',html:ICONS[ic],iconSize:[size,size],iconAnchor:[size/2,size/2]})}):L.circleMarker([a.lat,a.lon],{radius:3.5,weight:1,color:'#0b1117',fillOpacity:.95});layer.bindTooltip(()=>{const x=byHex.get(hex)||a;return esc(`${name(x)} ${typeName(x)} · ${fmtAlt(x)}`)},{direction:'top'});layer.on('click',()=>startTrack(hex));layer.addTo(map);m={kind,icon:ic,size,layer};markers.set(hex,m)}m.layer.setLatLng([a.lat,a.lon]);if(kind==='plane'){const el=m.layer.getElement();el.style.setProperty('--c',color(a));el.firstElementChild.style.transform=`rotate(${a.trk||0}deg)`;el.classList.toggle('sel',isTracked(a));m.layer.setZIndexOffset(isTracked(a)?1000:0)}else m.layer.setStyle({fillColor:color(a)})}
function visibleAircraft(){const out=new Map();for(const a of st.region)if($('#ground').checked||!a.ground)out.set(a.hex,a);if(st.trackAc)out.set(st.trackAc.hex,mergeAircraft(out.get(st.trackAc.hex),st.trackAc));return[...out.values()]}
function renderRoutes(){routeLayer.clearLayers();for(const[call,route]of routes){if(!route||!route.origin||!route.dest)continue;const ac=st.region.find(a=>a.call===call)||st.trackAc;if(!ac)continue;const col=color(ac),o=route.origin,d=route.dest;L.polyline([[o.lat,o.lon],[d.lat,d.lon]],{color:col,weight:2,opacity:.65,dashArray:'7 7'}).bindTooltip(`${esc(call)} · ${esc(airportCity(o))} → ${esc(airportCity(d))} (airport-to-airport)` ).addTo(routeLayer);for(const apt of[o,d])L.circleMarker([apt.lat,apt.lon],{radius:4,color:col,fillColor:col,fillOpacity:.9,weight:1}).bindTooltip(esc(airportCity(apt))).addTo(routeLayer)}}
function renderMap(){const bounds=map.getBounds().pad(.25),zoom=map.getZoom()>=PLANE_ZOOM,keep=new Set();for(const a of byHex.values()){const tr=isTracked(a);if(!tr&&!bounds.contains([a.lat,a.lon]))continue;upsert(a,(tr||zoom)?'plane':'dot');keep.add(a.hex)}for(const[hex,m]of markers)if(!keep.has(hex)){map.removeLayer(m.layer);markers.delete(hex)}}
function renderTrack(){const box=$('#track');if(!st.q){box.hidden=true;return}box.hidden=false;const a=st.trackAc;if(!a){box.innerHTML=`<h2>${esc(st.label)}</h2><p>Not seen yet. Checking every few seconds.</p><button id="stop">Stop tracking</button>`;return}const route=routes.get(a.call);box.innerHTML=`<h2>${esc(name(a))}</h2><p class="kind">${esc(typeName(a))}</p><p>${esc([a.reg,a.type,tc(a.op),a.hex.toUpperCase()].filter(Boolean).join(' · '))}</p><span>${phase(a)}</span><dl><div>Altitude: ${esc(fmtAlt(a))}</div><div>Ground speed: ${a.gs!=null?Math.round(a.gs)+' kt':'n/a'}</div><div>Vertical rate: ${a.vs!=null?Math.round(a.vs)+' fpm':'n/a'}</div><div>Heading: ${a.trk!=null?Math.round(a.trk)+'°':'n/a'}</div><div>From home: ${Math.round(miles(a.lat,a.lon))} mi</div><div>Position age: ${Math.round(a.seen||0)} s</div></dl>${route?`<p><b>Route:</b> ${esc(airportCity(route.origin))} → ${esc(airportCity(route.dest))}</p>`:''}<label><input id="follow" type="checkbox" ${st.follow?'checked':''}> Keep it centered</label><p><button id="stop">Stop tracking</button></p>`}
function render(){const list=visibleAircraft();byHex=new Map(list.map(a=>[a.hex,a]));renderMap();renderRoutes();const rows=list.map(a=>({a,d:miles(a.lat,a.lon)})).sort((x,y)=>x.d-y.d),shown=rows.slice(0,LIST_MAX);$('#list').innerHTML=`<caption>${rows.length} aircraft in range; route lines appear when route data is available</caption><thead><tr><th>Flight</th><th>Type</th><th>Altitude</th><th>Speed</th><th>Miles</th></tr></thead><tbody>`+shown.map(({a,d})=>`<tr data-hex="${esc(a.hex)}" class="${isTracked(a)?'sel':''}" title="${esc(typeName(a))}"><td>${esc(name(a))}</td><td>${esc(a.type||'—')}</td><td>${esc(fmtAlt(a))}</td><td>${a.gs!=null?Math.round(a.gs)+' kt':''}</td><td>${d.toFixed(0)}</td></tr>`).join('')+'</tbody>';renderTrack();$('#status').textContent=st.error||`Source: ${st.source||'Loading…'} · ${st.region.length} aircraft · ${st.ready}/${st.total} sections`}
async function getJSON(url){const r=await fetch(url,{cache:'no-store'}),d=await r.json();if(!r.ok)throw Error(d.error||'Request failed');return d}
async function loadRegion(){try{const d=await getJSON('/api/region');st.region=d.aircraft.map(a=>mergeAircraft(st.region.find(x=>x.hex===a.hex),a));st.source=d.source;st.updated=d.time;st.ready=d.tiles_ready;st.total=d.tiles_total;st.error=d.error&&!d.aircraft.length?d.error:''}catch(e){st.error="Can't reach the Pi. Retrying…"}}
async function loadRoutes(){const calls=[...new Set(visibleAircraft().map(a=>a.call).filter(c=>/^[A-Z]{3}\d{1,4}[A-Z]{0,2}$/.test(c)))].slice(0,40);if(!calls.length)return;try{const d=await getJSON('/api/routes?c='+encodeURIComponent(calls.join(',')));for(const[c,r]of Object.entries(d.routes||{}))routes.set(c,r);renderRoutes()}catch(e){}}
async function loadTrack(){const q=st.q;if(!q)return;const gen=trackGeneration,seq=++trackSequence;try{const d=await getJSON('/api/track?q='+encodeURIComponent(q));if(gen!==trackGeneration||q!==st.q||seq<lastTrackApplied)return;lastTrackApplied=seq;if(d.aircraft){const candidate=mergeAircraft(st.region.find(x=>x.hex===d.aircraft.hex),d.aircraft);st.trackAc=mergeAircraft(st.trackAc,candidate);if(d.route)routes.set(st.trackAc.call,d.route);st.q=st.trackAc.hex;if(st.follow)map.panTo([st.trackAc.lat,st.trackAc.lon],{animate:true})}else if(!st.trackAc)st.trackAc=null;trailLine.setLatLngs(d.trail||[])}catch(e){}}
async function tick(){if(document.hidden)return;await Promise.all([loadRegion(),loadTrack()]);await loadRoutes();render()}
function startTrack(q,lbl){trackGeneration++;lastTrackApplied=0;const known=st.region.find(a=>a.hex===q);st.q=q;st.label=lbl||(known?name(known):q.toUpperCase());st.trackAc=known?mergeAircraft(null,known):null;trailLine.setLatLngs([]);render();loadTrack().then(render)}function stopTrack(){trackGeneration++;st.q='';st.trackAc=null;trailLine.setLatLngs([]);render()}
$('#search').addEventListener('submit',e=>{e.preventDefault();const q=$('#q').value.trim();if(q)startTrack(q,q.toUpperCase());else stopTrack()});$('#ground').addEventListener('change',render);$('#list').addEventListener('click',e=>{const tr=e.target.closest('tr[data-hex]');if(tr)startTrack(tr.dataset.hex)});$('#track').addEventListener('click',e=>{if(e.target.id==='stop')stopTrack()});$('#track').addEventListener('change',e=>{if(e.target.id==='follow'){st.follow=e.target.checked;if(st.follow&&st.trackAc)map.panTo([st.trackAc.lat,st.trackAc.lon],{animate:true})}});map.on('moveend zoomend',renderMap);document.addEventListener('visibilitychange',()=>{if(!document.hidden)tick()});tick();setInterval(tick,POLL_MS);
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
                touch();page=PAGE.replace('__LAT__',str(HOME_LAT)).replace('__LON__',str(HOME_LON)).replace('__RADIUS_MI__',str(RADIUS_MI));self.send_body(200,'text/html; charset=utf-8',page)
            elif url.path=='/api/region': touch();self.send_json(200,region_snapshot())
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
    server=ThreadingHTTPServer(('0.0.0.0',PORT),Handler);print(f'Overhead is running: {len(TILES)} map sections cover a {RADIUS_MI}-mile radius.');print(f'Open http://localhost:{PORT} (or this Pi address). Ctrl+C to stop.')
    try:server.serve_forever()
    except KeyboardInterrupt:print('\nStopped.')
