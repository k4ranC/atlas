"""Named places, so Atlas knows which home you are in while you travel.

The phone reports coordinates (a Shortcut posts to /api/location); saving the current spot under a
name turns it into a place. From then on Atlas can answer "where am I", and anything that depends
on location -- weather, timezone, whether you are home -- follows you instead of being pinned to one
city in the config.
"""
from __future__ import annotations
import json
import logging
import math
import threading
import time
from datetime import datetime
from typing import Callable

import httpx

from .config import DATA, CONFIG

log = logging.getLogger("atlas.places")
PLACES = DATA / "places.json"
_lock = threading.Lock()

DEFAULT_RADIUS_M = 200.0


def _read() -> dict:
    try:
        return json.loads(PLACES.read_text(encoding="utf-8"))
    except Exception:
        return {"places": {}, "current": None}


def _write(db: dict) -> None:
    try:
        PLACES.write_text(json.dumps(db, indent=1), encoding="utf-8")
    except Exception:
        log.exception("could not save places")


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Metres between two coordinates (haversine)."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def report_location(lat: float, lon: float, accuracy_m: float | None = None) -> dict:
    """Called when the phone tells us where it is. Returns the resolved place (if any)."""
    with _lock:
        db = _read()
        prev = db.get("current") or {}
        cur = {"lat": float(lat), "lon": float(lon), "accuracy_m": accuracy_m,
               "at": datetime.now().isoformat(timespec="seconds"), "ts": time.time()}
        # Keep the zone while he stays within about 50 km; look it up again only after a real move.
        moved = not prev.get("tz") or distance_m(prev.get("lat", 0), prev.get("lon", 0), lat, lon) > 50_000
        if not moved:
            cur["tz"] = prev["tz"]
        db["current"] = cur
        _write(db)
    if moved:
        threading.Thread(target=_store_timezone, args=(float(lat), float(lon)), daemon=True, name="location-tz").start()
    here = where_am_i()
    log.info("location %.5f,%.5f -> %s", lat, lon, here.get("place") or "somewhere new")
    return here


def _store_timezone(lat: float, lon: float) -> None:
    """Find the time zone at a coordinate (Open-Meteo, no key) and keep it on the current fix, so every
    time shown follows him when he travels. Network call; runs in the background."""
    try:
        r = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=15,
                      params={"latitude": lat, "longitude": lon, "timezone": "auto"})
        r.raise_for_status()
        tz = r.json().get("timezone")
    except Exception:
        log.debug("timezone lookup failed", exc_info=True)
        return
    if not tz or tz == "GMT":
        return
    with _lock:
        db = _read()
        cur = db.get("current") or {}
        if cur and distance_m(cur["lat"], cur["lon"], lat, lon) <= 50_000:
            if cur.get("tz") != tz:
                log.info("time zone now %s", tz)
            cur["tz"] = tz
            _write(db)


def current_coords() -> tuple[float, float] | None:
    cur = _read().get("current")
    if not cur:
        return None
    return float(cur["lat"]), float(cur["lon"])


def save_place(name: str, lat: float | None = None, lon: float | None = None,
               kind: str = "home", radius_m: float = DEFAULT_RADIUS_M) -> tuple[bool, str]:
    """Name the spot you are standing in (or explicit coordinates). kind: home | work | other."""
    name = name.strip()
    kind = (kind or "home").strip().lower()   # the phone Shortcut sends "Home"; every test here is lower-case
    if not name:
        return False, "What should I call this place?"
    if lat is None or lon is None:
        here = current_coords()
        if not here:
            return False, ("I don't know where you are yet. Run the \"Atlas: save this place\" Shortcut "
                           "on your phone, which sends me your location.")
        lat, lon = here
    with _lock:
        db = _read()
        db.setdefault("places", {})[name.lower()] = {
            "name": name, "lat": float(lat), "lon": float(lon), "kind": kind,
            "radius_m": float(radius_m), "saved": datetime.now().isoformat(timespec="seconds")}
        _write(db)
    log.info("saved place %r (%s) at %.5f,%.5f", name, kind, lat, lon)
    return True, f"Saved this spot as {name}."


def set_subtext(name: str, subtext: str) -> bool:
    """A short description shown under the place's name ("apartment", "landed property"). Display only: unlike `kind`,
    it never changes whether Atlas treats the place as home."""
    with _lock:
        db = _read()
        p = db.get("places", {}).get(name.strip().lower())
        if p is None:
            return False
        if subtext.strip():
            p["subtext"] = subtext.strip()
        else:
            p.pop("subtext", None)
        _write(db)
        return True


def forget_place(name: str) -> bool:
    with _lock:
        db = _read()
        if db.get("places", {}).pop(name.strip().lower(), None) is None:
            return False
        _write(db)
        return True


def list_places() -> list[dict]:
    db = _read()
    cur = db.get("current")
    out = []
    for p in db.get("places", {}).values():
        d = None
        if cur:
            d = round(distance_m(cur["lat"], cur["lon"], p["lat"], p["lon"]))
        out.append({"name": p["name"], "kind": p.get("kind", "other"), "subtext": p.get("subtext", ""),
                    "radius_m": p.get("radius_m", DEFAULT_RADIUS_M),
                    "metres_away": d, "here": bool(d is not None and d <= p.get("radius_m", DEFAULT_RADIUS_M))})
    out.sort(key=lambda x: (x["metres_away"] is None, x["metres_away"]))
    return out


def where_am_i() -> dict:
    """Nearest saved place you are actually inside, plus how fresh the fix is."""
    db = _read()
    cur = db.get("current")
    if not cur:
        return {"place": None, "kind": None, "coords": None, "known": False,
                "note": "no location reported from the phone yet"}
    best, best_d = None, None
    for p in db.get("places", {}).values():
        d = distance_m(cur["lat"], cur["lon"], p["lat"], p["lon"])
        if best_d is None or d < best_d:
            best, best_d = p, d
    inside = bool(best and best_d is not None and best_d <= best.get("radius_m", DEFAULT_RADIUS_M))
    age = time.time() - float(cur.get("ts") or 0)
    return {"place": best["name"] if inside else None,
            "kind": str(best.get("kind") or "").lower() if inside else None,
            "nearest": (best or {}).get("name"),
            "nearest_kind": str((best or {}).get("kind") or "").lower(),
            "metres_to_nearest": round(best_d) if best_d is not None else None,
            "coords": {"lat": cur["lat"], "lon": cur["lon"]},
            "reported": cur.get("at"), "minutes_ago": round(age / 60),
            "stale": age > 6 * 3600, "known": True}


def at_home() -> bool:
    """True when you are inside any place saved as a home. Used by presence."""
    here = where_am_i()
    return bool(here.get("place") and (here.get("kind") or "") == "home")


WEATHER_MAX_AGE_MIN = 14 * 24 * 60   # a fortnight; beyond that a fix says nothing about today


def location_for_weather() -> tuple[float, float, str]:
    """Where to report weather for: wherever the phone last said you are, else the configured city.
    Yesterday's fix still beats the configured city, which may be on another continent, so `stale`
    (six hours, right for "am I home?") is far too strict here: only give up when the fix is ancient."""
    loc = CONFIG.get("location", {})
    here = where_am_i()
    if here.get("known") and here.get("coords") and (here.get("minutes_ago") or 0) <= WEATHER_MAX_AGE_MIN:
        c = here["coords"]
        return c["lat"], c["lon"], (here.get("place") or here.get("nearest") or "your current location")
    return float(loc.get("latitude", 0)), float(loc.get("longitude", 0)), str(loc.get("city", "home"))


LABEL_MAX_AGE_MIN = 60           # a fix older than this says nothing about where he is *now*
_labels: dict[tuple[float, float], str] = {}
_fetching: set[tuple[float, float]] = set()


def reverse_label(lat: float, lon: float) -> str | None:
    """"Market Street, Leeds" for a coordinate: the nearest street or landmark and the town. Network call."""
    r = httpx.get("https://nominatim.openstreetmap.org/reverse", timeout=15,
                  params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 17, "addressdetails": 1},
                  headers={"User-Agent": "Atlas-personal-assistant/1.0"})
    r.raise_for_status()
    a = r.json().get("address") or {}
    spot = next((a[k] for k in ("amenity", "building", "leisure", "shop", "tourism", "road", "pedestrian", "footway", "path",
                                "neighbourhood", "suburb") if a.get(k)), None)
    town = next((a[k] for k in ("suburb", "city", "town", "village", "county") if a.get(k) and a[k] != spot), None)
    return ", ".join(x for x in (spot, town) if x) or None


def location_label(on_ready: Callable[[], None] | None = None) -> str:
    """Where he is, in words, for the screen: a saved place by name, else the street and town from a reverse lookup,
    else "Away" when no fresh fix says where he is. The lookup runs in the background and calls on_ready when it lands;
    until then this says "Locating"."""
    here = where_am_i()
    if not here.get("known") or (here.get("minutes_ago") or 0) > LABEL_MAX_AGE_MIN:
        return "Away"
    if here.get("place"):
        return here["place"]
    c = here["coords"]
    key = (round(c["lat"], 3), round(c["lon"], 3))          # about 100 m: a walk doesn't ask again at every step
    if key in _labels:
        return _labels[key]
    if key not in _fetching:
        _fetching.add(key)

        def work() -> None:
            try:
                _labels[key] = reverse_label(c["lat"], c["lon"]) or "Somewhere new"
            except Exception:
                log.debug("reverse lookup failed", exc_info=True)
            finally:
                _fetching.discard(key)
                if len(_labels) > 200:
                    _labels.pop(next(iter(_labels)))
                if on_ready:
                    on_ready()
        threading.Thread(target=work, daemon=True, name="reverse-label").start()
    return "Locating"
