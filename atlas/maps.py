"""Places on a map, and routes between them.

Everything here is free and keyless on purpose: Nominatim for turning a name into coordinates,
OSRM for the route, OpenStreetMap tiles for the picture. A Google or Mapbox key would be tidier
and would also mean anyone running Atlas has to go and get one, plus a bill once it is used in
anger. Both services ask for a real User-Agent and light use, which is what this does.

Saved places come first. "How far is school" should not be a web lookup when he has already told
Atlas where home is, so the name is matched against places.json before anything goes out.
"""
from __future__ import annotations
import logging
import time
from typing import Any

import httpx

from . import places as places_mod

log = logging.getLogger("atlas.maps")

UA = "Atlas personal assistant (https://github.com/k4ranC/atlas)"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
OSRM = "https://router.project-osrm.org/route/v1"
PROFILES = {"drive": "driving", "driving": "driving", "car": "driving",
            "walk": "foot", "walking": "foot", "foot": "foot",
            "cycle": "bike", "cycling": "bike", "bike": "bike"}
# Ordinary speeds, for the modes the routing service will not time for us. Walking is a real
# pavement pace with crossings, not a treadmill figure.
SPEED_KMH = {"foot": 4.8, "bike": 15.0}
ALREADY_THERE_M = 75          # closer than this and "how far" has no useful answer

_geo_cache: dict[str, tuple[float, tuple[float, float, str]]] = {}
_last_call = 0.0


def _polite() -> None:
    """Nominatim asks for at most one request a second, so honour it rather than get blocked."""
    global _last_call
    wait = 1.05 - (time.time() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.time()


def resolve(name: str) -> dict[str, Any] | None:
    """A name to a point. Saved places win, then the current location, then a web lookup."""
    q = (name or "").strip()
    if not q:
        return None
    low = q.lower()

    if low in ("here", "me", "my location", "where i am", "current location"):
        here = places_mod.where_am_i()
        c = here.get("coords")
        if c:
            return {"lat": c["lat"], "lon": c["lon"], "label": here.get("place") or "where you are",
                    "source": "your phone"}

    for p in places_mod.list_places():
        nm = p["name"].lower()
        if low == nm or low in nm or nm in low:
            db = places_mod._read().get("places", {}).get(p["name"].lower(), {})
            if db:
                return {"lat": db["lat"], "lon": db["lon"], "label": p["name"], "source": "a place you saved"}

    hit = _geo_cache.get(low)
    if hit and time.time() - hit[0] < 86400:
        lat, lon, label = hit[1]
        return {"lat": lat, "lon": lon, "label": label, "source": "OpenStreetMap"}

    # Bias the search towards where he actually is, so "school" or "the station" resolve nearby
    # rather than to the first match on the planet.
    # Ask for several and take the nearest, rather than trusting the first. Nominatim's viewbox is
    # only a soft preference, so "Leeds train station" from the middle of Leeds was answering with
    # Crossgates, four miles out, purely because it scored better on the name. Ranking by distance
    # picks the one a person standing here would have meant, without excluding somewhere genuinely
    # far away: ask about another city and every candidate is in that city anyway.
    params = {"q": q, "format": "jsonv2", "limit": 6}
    here = places_mod.where_am_i()
    if here.get("coords"):
        c = here["coords"]
        d = 0.75                                  # roughly 80 km, enough for a city and its edges
        params["viewbox"] = f"{c['lon'] - d},{c['lat'] + d},{c['lon'] + d},{c['lat'] - d}"
    try:
        _polite()
        r = httpx.get(NOMINATIM, params=params, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
        rows = r.json()
    except Exception:
        log.exception("geocoding failed for %r", q)
        return None
    if not rows:
        return None
    row = rows[0]
    if here.get("coords") and len(rows) > 1:
        c = here["coords"]
        try:
            row = min(rows, key=lambda x: places_mod.distance_m(c["lat"], c["lon"],
                                                               float(x["lat"]), float(x["lon"])))
        except (KeyError, TypeError, ValueError):
            row = rows[0]
    label = row.get("display_name", q).split(",")[0]
    lat, lon = float(row["lat"]), float(row["lon"])
    _geo_cache[low] = (time.time(), (lat, lon, label))
    return {"lat": lat, "lon": lon, "label": label, "source": "OpenStreetMap"}


def route(origin: str, destination: str, mode: str = "drive") -> dict[str, Any]:
    """Distance, time and the line on the map between two places."""
    a, b = resolve(origin), resolve(destination)
    if not a:
        return {"error": f"I couldn't find {origin!r}"}
    if not b:
        return {"error": f"I couldn't find {destination!r}"}
    profile = PROFILES.get((mode or "drive").strip().lower(), "driving")
    # The public OSRM demo only actually serves the driving profile: ask it for foot or bike and
    # it answers anyway, at car speeds, so a ten-minute walk came back as three minutes. Take the
    # driving geometry and time the journey ourselves at a human speed instead of repeating a
    # number that is plainly wrong. The line is a road route rather than a footpath, so the
    # distance is close but not exact -- which is the honest trade for needing no account.
    url = f"{OSRM}/driving/{a['lon']},{a['lat']};{b['lon']},{b['lat']}"
    try:
        r = httpx.get(url, params={"overview": "full", "geometries": "geojson",
                                   "steps": "true", "annotations": "false"},
                      headers={"User-Agent": UA}, timeout=20)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log.warning("routing failed: %s", e)
        return {"from": a, "to": b, "error": "routing service unavailable",
                "straight_line_km": round(places_mod.distance_m(a["lat"], a["lon"], b["lat"], b["lon"]) / 1000, 1)}
    if data.get("code") != "Ok" or not data.get("routes"):
        return {"from": a, "to": b, "error": "no route found"}
    leg = data["routes"][0]
    coords = [[pt[1], pt[0]] for pt in leg["geometry"]["coordinates"]]       # OSRM gives lon,lat
    km = leg["distance"] / 1000
    crow = places_mod.distance_m(a["lat"], a["lon"], b["lat"], b["lon"]) / 1000

    if crow * 1000 < ALREADY_THERE_M:
        return {"from": a, "to": b, "mode": profile, "distance_km": 0.0, "minutes": 0,
                "spoken": "you're already there", "line": []}

    # On foot the road route can be wildly wrong over short distances: the line above is a driving
    # route, so a one-way system sends it right around the block for two doors apart. When the
    # detour is out of proportion at walking range, fall back to the straight line with a modest
    # allowance for streets not running in straight lines.
    approx = False
    if profile in SPEED_KMH and crow < 1.5 and km > crow * 1.4:
        km, approx = crow * 1.25, True

    mins = leg["duration"] / 60 if profile == "driving" else km / SPEED_KMH[profile] * 60
    return {"from": a, "to": b, "mode": profile,
            "timing": "from the route" if profile == "driving"
                      else ("straight-line estimate: the road route detours" if approx
                            else "estimated from the distance"),
            "distance_km": round(km, 1), "distance_miles": round(km * 0.621371, 1),
            "minutes": round(mins),
            "spoken": f"{_dist(km)}, about {_mins(mins)} by {_say_mode(profile)}",
            "directions": _directions(leg),
            "line": _thin(coords)}


# OSRM's manoeuvre vocabulary, in the words a person would use.
_TURNS = {"left": "Left", "slight left": "Slight left", "sharp left": "Sharp left",
          "right": "Right", "slight right": "Slight right", "sharp right": "Sharp right",
          "straight": "Straight on", "uturn": "Turn around"}


def _directions(leg: dict, limit: int = 8) -> list[str]:
    """Turn-by-turn, condensed to the turns worth hearing.

    OSRM emits a step for every geometry change, including the ones nobody would call a
    direction: five metres onto a slip road, a lane merge, a bend. Anything under a short
    threshold is dropped unless it is the start or the arrival, and the list is capped, because a
    card with forty lines on it is not directions -- it is a wall.
    """
    steps = (leg.get("legs") or [{}])[0].get("steps") or []
    out: list[str] = []
    for i, st in enumerate(steps):
        man = st.get("maneuver") or {}
        kind, mod = man.get("type", ""), man.get("modifier", "")
        road = (st.get("name") or "").strip()
        metres = int(st.get("distance") or 0)
        if kind == "depart":
            out.append(f"Set off{' along ' + road if road else ''}")
            continue
        if kind == "arrive":
            out.append("Arrive")
            continue
        if metres < 40 and 0 < i < len(steps) - 2:
            continue                                  # too short to be a direction
        turn = _TURNS.get(mod, mod.capitalize() or "Continue")
        if kind == "roundabout" or kind == "rotary":
            exit_no = man.get("exit")
            out.append(f"At the roundabout, take exit {exit_no}" if exit_no else "At the roundabout")
        elif road:
            out.append(f"{turn} onto {road}" + (f" ({_short(metres)})" if metres >= 150 else ""))
        else:
            out.append(turn)
    # Keep the beginning and the end, which are the parts that orient you, and thin the middle.
    if len(out) > limit:
        keep = [out[0]] + out[1:-1][: limit - 2] + [out[-1]]
        out = keep
    return out


def _short(metres: int) -> str:
    return f"{metres} m" if metres < 1000 else f"{metres / 1000:.1f} km"


def _thin(coords: list[list[float]], keep: int = 240) -> list[list[float]]:
    """A route can be thousands of points; the card needs a shape, not survey data."""
    if len(coords) <= keep:
        return [[round(a, 5), round(b, 5)] for a, b in coords]
    step = len(coords) / keep
    out = [coords[int(i * step)] for i in range(keep)]
    out.append(coords[-1])
    return [[round(a, 5), round(b, 5)] for a, b in out]


def _dist(km: float) -> str:
    miles = km * 0.621371
    if miles < 0.6:
        return f"{round(km * 1000 / 10) * 10} metres"
    return f"{miles:.1f} miles" if miles < 10 else f"{round(miles)} miles"


def _mins(m: float) -> str:
    if m < 60:
        return f"{round(m)} minutes"
    h, rest = divmod(round(m), 60)
    hh = "an hour" if h == 1 else f"{h} hours"
    return hh if not rest else f"{hh} and {rest} minutes"


def _say_mode(profile: str) -> str:
    return {"driving": "car", "foot": "foot", "bike": "bike"}.get(profile, profile)
