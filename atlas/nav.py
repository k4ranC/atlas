"""Directions, and live guidance as the user walks.

Routes come from the free OpenStreetMap-based routers (foot, bike and car), places are found with
Nominatim, and neither needs a key. Guidance rides on the location fixes the phone already sends: each
fix is checked against the route, and the next turn is announced as it gets close.
"""
from __future__ import annotations
import json
import logging
import math
import threading
import time
from datetime import datetime

import httpx

from .config import DATA
from . import places

log = logging.getLogger("atlas.nav")
GEOCACHE = DATA / "geocache.json"
UA = {"User-Agent": "Atlas-personal-assistant/1.0"}
ROUTERS = {"foot": "routed-foot", "walk": "routed-foot", "walking": "routed-foot",
           "bike": "routed-bike", "cycle": "routed-bike", "cycling": "routed-bike",
           "car": "routed-car", "drive": "routed-car", "driving": "routed-car"}
MODE_NAME = {"routed-foot": "walking", "routed-bike": "cycling", "routed-car": "driving"}

ANNOUNCE_M = {"routed-foot": 110.0, "routed-bike": 200.0, "routed-car": 400.0}   # how far ahead a turn is called out
ARRIVE_M = 35.0
OFF_ROUTE_M = 90.0
REROUTE_GAP_S = 120

_lock = threading.Lock()
_active: dict | None = None


# ------------------------------------------------------------------ geometry
def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Metres between two (lat, lon) points."""
    return places.distance_m(a[0], a[1], b[0], b[1])


def _project(pt: tuple[float, float], line: list[tuple[float, float]], cum: list[float]) -> tuple[float, float]:
    """Where pt sits on the route: (metres travelled along it, metres off it), from the nearest point on any segment.
    `cum[i]` is the route length up to vertex i."""
    best_off, best_along = float("inf"), 0.0
    lat0 = math.radians(pt[0])
    kx, ky = 111320.0 * math.cos(lat0), 110540.0          # metres per degree at this latitude
    px, py = pt[1] * kx, pt[0] * ky
    for i, ((la1, lo1), (la2, lo2)) in enumerate(zip(line, line[1:])):
        ax, ay, bx, by = lo1 * kx, la1 * ky, lo2 * kx, la2 * ky
        dx, dy = bx - ax, by - ay
        seg = dx * dx + dy * dy
        t = 0.0 if seg == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg))
        off = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if off < best_off:
            best_off, best_along = off, cum[i] + t * (cum[i + 1] - cum[i])
    return best_along, best_off


# ------------------------------------------------------------------ finding places
def _cache_load() -> dict:
    try:
        return json.loads(GEOCACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def geocode(query: str) -> tuple[float, float, str] | None:
    """(lat, lon, label) for a saved place, a "lat,lon" pair, or free text such as "Science Building, University of Cambridge".
    Free text prefers matches near where the user is now. Answers are cached, so a lecture room is looked up once."""
    q = query.strip()
    if not q:
        return None
    for p in places.list_places():                               # a name the user saved beats any search
        if p["name"].lower() == q.lower():
            db = places._read()["places"][p["name"].lower()]
            return db["lat"], db["lon"], p["name"]
    try:
        la, lo = (float(x) for x in q.split(","))
        if abs(la) <= 90 and abs(lo) <= 180:
            return la, lo, f"{la:.5f}, {lo:.5f}"
    except ValueError:
        pass
    here = places.current_coords()
    key = q.lower() + (f"@{round(here[0], 1)},{round(here[1], 1)}" if here else "")
    cache = _cache_load()
    if key in cache:
        c = cache[key]
        return c["lat"], c["lon"], c["label"]
    # Nominatim reads "Science Building, University of Cambridge" as an address and finds nothing, so commas become spaces.
    # Near the user first (a hard ~30 km fence, else "Science Building" finds the wrong city), then anywhere.
    flat = " ".join(part.strip() for part in q.split(","))
    tries = [(flat, True), (q.split(",")[0].strip(), True), (flat, False)] if here else [(flat, False)]
    h = None
    for i, (text, bounded) in enumerate(dict.fromkeys(tries)):
        if i:
            time.sleep(1.1)                                      # Nominatim's fair-use limit is one request a second
        params = {"q": text, "format": "jsonv2", "limit": 1}
        if bounded and here:
            params.update(viewbox=f"{here[1] - 0.3},{here[0] + 0.2},{here[1] + 0.3},{here[0] - 0.2}", bounded=1)
        r = httpx.get("https://nominatim.openstreetmap.org/search", params=params, headers=UA, timeout=15)
        r.raise_for_status()
        if r.json():
            h = r.json()[0]
            break
    if h is None:
        return None
    out = (float(h["lat"]), float(h["lon"]), h.get("name") or h.get("display_name", q).split(",")[0])
    cache[key] = {"lat": out[0], "lon": out[1], "label": out[2]}
    try:
        GEOCACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    except OSError:
        log.debug("could not write geocode cache", exc_info=True)
    return out


# ------------------------------------------------------------------ routes
def _phrase(step: dict) -> str:
    """One spoken instruction from an OSRM step."""
    m = step.get("maneuver", {})
    kind, mod = m.get("type", ""), (m.get("modifier") or "").strip()
    road = step.get("name") or ""
    onto = f" onto {road}" if road else ""
    if kind == "depart":
        return f"Head off along {road}" if road else "Set off"
    if kind == "arrive":
        return "You have arrived" if not mod else f"Your destination is on the {mod.split()[-1]}"
    if kind in ("roundabout", "rotary", "roundabout turn"):
        exit_n = m.get("exit")
        return f"At the roundabout, take exit {exit_n}{onto}" if exit_n else f"Go round the roundabout{onto}"
    if kind == "continue" or mod == "straight":
        return f"Continue straight{(' on ' + road) if road else ''}"
    if mod == "uturn":
        return "Make a U-turn"
    if kind in ("fork", "end of road", "turn", "new name", "on ramp", "off ramp") and mod:
        return f"{'Keep' if kind == 'fork' else 'Turn'} {mod}{onto}"
    return f"Continue{onto}" if road else "Continue"


def route(origin: tuple[float, float], dest: tuple[float, float], mode: str = "foot") -> dict:
    """Full route: distance, duration, and each step with the point where it happens."""
    prof = ROUTERS.get(mode.strip().lower(), "routed-foot")
    url = (f"https://routing.openstreetmap.de/{prof}/route/v1/driving/"
           f"{origin[1]},{origin[0]};{dest[1]},{dest[0]}")
    r = httpx.get(url, params={"overview": "full", "geometries": "geojson", "steps": "true"}, headers=UA, timeout=20)
    r.raise_for_status()
    body = r.json()
    if body.get("code") != "Ok" or not body.get("routes"):
        raise RuntimeError(f"no route: {body.get('code')}")
    rt = body["routes"][0]
    steps = []
    for leg in rt["legs"]:
        for s in leg["steps"]:
            lon, lat = s["maneuver"]["location"]
            steps.append({"text": _phrase(s), "at": (lat, lon), "metres": round(s["distance"]), "road": s.get("name", "")})
    line = [(lat, lon) for lon, lat in rt["geometry"]["coordinates"]]
    cum = [0.0]
    for p1, p2 in zip(line, line[1:]):
        cum.append(cum[-1] + _dist(p1, p2))
    for st in steps:
        st["along"] = _project(st["at"], line, cum)[0]
    return {"profile": prof, "cum": cum, "mode": MODE_NAME[prof], "metres": round(rt["distance"]), "seconds": round(rt["duration"]),
            "steps": steps, "line": line, "dest": dest}


def _minutes(seconds: float) -> int:
    return max(1, round(seconds / 60))


def _say_distance(m: float) -> str:
    return f"{round(m / 10) * 10} metres" if m < 950 else f"{m / 1000:.1f} kilometres"


def directions(destination: str, mode: str = "foot", origin: str = "") -> dict:
    """Route summary from the phone's last position (or `origin`). Spoken-friendly: no ids, no geometry."""
    start = geocode(origin) if origin.strip() else None
    if start is None:
        here = places.current_coords()
        if not here:
            return {"error": "no_location", "note": "I don't know where the user is yet: their phone hasn't sent a location."}
        start = (here[0], here[1], "here")
    end = geocode(destination)
    if end is None:
        return {"error": "not_found", "note": f"Could not find '{destination}'. Try the building and university name."}
    rt = route((start[0], start[1]), (end[0], end[1]), mode)
    return {"destination": end[2], "mode": rt["mode"], "distance": _say_distance(rt["metres"]),
            "minutes": _minutes(rt["seconds"]), "arrive_by": datetime.fromtimestamp(time.time() + rt["seconds"]).strftime("%I:%M %p").lstrip("0"),
            "steps": [f"{s['text']} ({_say_distance(s['metres'])})" for s in rt["steps"] if s["metres"] >= 15]}


# ------------------------------------------------------------------ live guidance
def start(destination: str, mode: str = "foot") -> dict:
    """Begin guiding. From now on every location fix from the phone calls on_location()."""
    global _active
    here = places.current_coords()
    if not here:
        return {"error": "no_location", "note": "I don't know where the user is yet: their phone hasn't sent a location."}
    end = geocode(destination)
    if end is None:
        return {"error": "not_found", "note": f"Could not find '{destination}'. Try the building and university name."}
    rt = route(here, (end[0], end[1]), mode)
    with _lock:
        _active = {"dest_name": end[2], "dest": (end[0], end[1]), "mode": mode, "route": rt,
                   "announced": {0}, "started": time.time(), "last_reroute": 0.0}
    first = rt["steps"][0]["text"] if rt["steps"] else "Set off"      # said now; on_location skips step 0
    log.info("guidance started to %s (%s, %d m)", end[2], rt["mode"], rt["metres"])
    return {"guiding": True, "destination": end[2], "mode": rt["mode"], "distance": _say_distance(rt["metres"]),
            "minutes": _minutes(rt["seconds"]), "first": first}


def stop() -> bool:
    global _active
    with _lock:
        was, _active = _active is not None, None
    return was


def status() -> dict:
    with _lock:
        a = _active
    if not a:
        return {"guiding": False}
    rt = a["route"]
    here = places.current_coords()
    along = _project(here, rt["line"], rt["cum"])[0] if here else 0.0
    nxt = next((st for k, st in enumerate(rt["steps"]) if st["along"] > along + 10 and k > 0), rt["steps"][-1])
    return {"guiding": True, "destination": a["dest_name"], "mode": rt["mode"], "next": nxt["text"],
            "metres_to_next": round(max(0.0, nxt["along"] - along)) if here else None,
            "metres_to_destination": round(_dist(here, a["dest"])) if here else None}


def on_location(lat: float, lon: float) -> tuple[list[str], dict | None]:
    """Called for every phone fix. Returns (things to say, card for the screen). Cheap unless a reroute is needed."""
    global _active
    with _lock:
        a = _active
    if not a:
        return [], None
    pt = (lat, lon)
    say: list[str] = []
    to_dest = _dist(pt, a["dest"])
    if to_dest <= ARRIVE_M:
        with _lock:
            _active = None
        return [f"You have arrived at {a['dest_name']}, sir."], {"remove": True}
    rt = a["route"]
    along, off = _project(pt, rt["line"], rt["cum"])
    if off > OFF_ROUTE_M and time.time() - a["last_reroute"] > REROUTE_GAP_S:
        a["last_reroute"] = time.time()
        try:
            rt = route(pt, a["dest"], a["mode"])
            with _lock:
                a.update(route=rt, announced={0})
            along, off = 0.0, 0.0
            say.append(f"Rerouting. {_minutes(rt['seconds'])} minutes to {a['dest_name']}.")
        except Exception:
            log.warning("reroute failed", exc_info=True)
    steps = rt["steps"]
    # The next turn is the first one still ahead. Fixes are a minute apart, so several may have gone by since the last
    # one: they are dropped silently rather than read out late.
    i = next((k for k, st in enumerate(steps) if st["along"] > along + 10 and k > 0), len(steps) - 1)
    a["announced"].update(range(i))
    step = steps[i]
    ahead = max(0.0, step["along"] - along)
    if i not in a["announced"] and ahead <= ANNOUNCE_M[rt["profile"]] and not step["text"].startswith("You have arrived"):
        a["announced"].add(i)
        say.append(f"In {_say_distance(ahead)}, {step['text'][0].lower() + step['text'][1:]}.")
    speed = max(1.0, rt["metres"] / max(1, rt["seconds"]))
    card = {"type": "card", "id": "navigation", "kicker": "directions", "icon": "pin", "title": f"To {a['dest_name']}",
            "subtitle": rt["mode"].capitalize(), "highlight": step["text"],
            "facts": [f"Next turn: {_say_distance(ahead)}", f"Remaining: {_say_distance(to_dest)}"],
            "footer": f"about {_minutes(to_dest / speed)} min left"}
    return say, card
