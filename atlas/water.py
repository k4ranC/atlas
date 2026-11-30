"""Daily water target: log what he drinks, and nudge him when he falls behind pace for the day.

The target is spread evenly across the waking day (from 8 am, or from when he woke if later, to 10 pm), so a nudge
means "you are behind where you should be by now", not just "drink water".
"""
from __future__ import annotations
import json
import logging
import threading
from datetime import datetime

from .config import DATA, CONFIG

log = logging.getLogger("atlas.water")
PATH = DATA / "water.json"
_lock = threading.Lock()

CFG = CONFIG.get("water") or {}
TARGET_ML = int(CFG.get("target_ml", 3000))
DAY_START = float(CFG.get("day_start_hour", 8))       # the pace runs from here (or his wake-up, if later) ...
DAY_END = float(CFG.get("day_end_hour", 22))          # ... to here, and there are no nudges outside the window
BEHIND_ML = int(CFG.get("nudge_when_behind_ml", 400)) # how far behind pace before he is nudged
NUDGE_GAP_MIN = int(CFG.get("nudge_gap_minutes", 90)) # never nudge more often than this
GLASS_ML = 250


def _today(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d")


def _load() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(d: dict) -> None:
    # only the last fortnight is kept
    for k in sorted(d)[:-14]:
        d.pop(k, None)
    PATH.write_text(json.dumps(d, indent=1), encoding="utf-8")


def log_water(ml: int, now: datetime | None = None) -> dict:
    """Add (or, if negative, take off) millilitres for today, and return the new status."""
    now = now or datetime.now()
    with _lock:
        d = _load()
        day = d.setdefault(_today(now), {"ml": 0})
        day["ml"] = max(0, int(day.get("ml", 0)) + int(ml))
        _save(d)
    return status(now)


def _hour(now: datetime) -> float:
    return now.hour + now.minute / 60


def expected_ml(now: datetime, start_hour: float | None = None) -> int:
    """Where he should be by now if he had spread the target evenly across the day."""
    start = max(DAY_START, start_hour or 0.0)
    if _hour(now) <= start:
        return 0
    return round(TARGET_ML * min(1.0, (_hour(now) - start) / max(1.0, DAY_END - start)))


def status(now: datetime | None = None, start_hour: float | None = None) -> dict:
    now = now or datetime.now()
    ml = int(_load().get(_today(now), {}).get("ml", 0))
    behind = max(0, expected_ml(now, start_hour) - ml)
    return {"ml": ml, "litres": round(ml / 1000, 2), "target_ml": TARGET_ML, "left_ml": max(0, TARGET_ML - ml),
            "behind_pace_ml": behind, "glasses_behind": round(behind / GLASS_ML), "done": ml >= TARGET_ML}


def nudge_due(now: datetime | None = None, start_hour: float | None = None) -> dict | None:
    """The status to nudge about right now, or None. Marks the nudge as given, so each is made once."""
    now = now or datetime.now()
    if not (DAY_START <= _hour(now) < DAY_END):
        return None
    st = status(now, start_hour)
    if st["done"] or st["behind_pace_ml"] < BEHIND_ML:
        return None
    with _lock:
        d = _load()
        day = d.setdefault(_today(now), {"ml": st["ml"]})
        last = day.get("last_nudge")
        if last:
            try:
                if (now - datetime.strptime(last, "%Y-%m-%dT%H:%M")).total_seconds() < NUDGE_GAP_MIN * 60:
                    return None
            except ValueError:
                pass
        day["last_nudge"] = now.strftime("%Y-%m-%dT%H:%M")
        _save(d)
    return st
