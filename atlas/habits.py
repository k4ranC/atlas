"""Daily habits Atlas nudges about: asked once each morning, and if it isn't done, asked again when he is next home."""
from __future__ import annotations
import json
import logging
import threading
from datetime import datetime, timedelta

from .config import DATA

log = logging.getLogger("atlas.habits")
PATH = DATA / "habits.json"
_lock = threading.Lock()
GIVE_UP_AFTER = timedelta(hours=3)  # no answer this long after asking counts as "not done yet"
EVENING_FROM = 18                   # if he was home all day, the follow-up comes at this hour
SETTLE = timedelta(minutes=10)      # let him get up before the first nudge
FALLBACK_HOUR = 11                  # no wake-up seen by then: ask the first time he is active


def _load() -> list[dict]:
    if not PATH.exists():
        return []
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")


def _today(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d")


def _at(now: datetime, hhmm: str) -> datetime:
    hh, mm = (int(x) for x in hhmm.split(":"))
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def _find(items: list[dict], name: str) -> dict | None:
    name = name.strip().lower()
    return next((h for h in items if name and (name in h["name"].lower() or h["name"].lower() in name)), None)


def add(name: str, text: str, at: str = "08:00") -> dict:
    """name: short handle ("exercise"). text: what Atlas says it is ("ten-minute morning circuit").
    at: "wake" (once he is up, whatever time that is) or a fixed 24h "HH:MM". Starts tomorrow."""
    now = datetime.now()
    if at != "wake":
        _at(now, at)                             # validates the time
    with _lock:
        items = [h for h in _load() if h["name"].lower() != name.strip().lower()]
        h = {"name": name.strip(), "text": text.strip(), "at": at, "asked": _today(now),
             "done": None, "pending_home": False}
        items.append(h)
        _save(items)
        return h


def list_all() -> list[dict]:
    return _load()


def remove(name: str) -> bool:
    with _lock:
        items = _load()
        h = _find(items, name)
        if not h:
            return False
        _save([x for x in items if x is not h])
        return True


def mark_done(name: str) -> bool:
    with _lock:
        items = _load()
        h = _find(items, name)
        if not h:
            return False
        h["done"], h["pending_home"] = _today(), False
        days = h.setdefault("log", [])
        if _today() not in days:
            days.append(_today())
            del days[:-400]
        _save(items)
        return True


def streak(h: dict, now: datetime | None = None) -> int:
    """Consecutive days done, ending today or yesterday (today not done yet does not break it)."""
    days = set(h.get("log") or [])
    if h.get("done"):
        days.add(h["done"])
    day = (now or datetime.now()).date()
    if day.strftime("%Y-%m-%d") not in days:
        day -= timedelta(days=1)
    n = 0
    while day.strftime("%Y-%m-%d") in days:
        n += 1
        day -= timedelta(days=1)
    return n


def defer_until_home(name: str) -> bool:
    with _lock:
        items = _load()
        h = _find(items, name)
        if not h:
            return False
        h["pending_home"] = True
        _save(items)
        return True


def due_asks(now: datetime, woke_at: datetime | None = None, active: bool = False) -> list[dict]:
    """Habits to ask about now (once a day). "wake" habits go ten minutes after he wakes (woke_at, today's wake-up);
    if none was seen, the first time he is active from 11 am. Fixed-time habits go at their time."""
    out = []
    with _lock:
        items = _load()
        for h in items:
            today = _today(now)
            if h.get("asked") == today or h.get("done") == today:
                continue
            if h["at"] == "wake":
                ready = now >= woke_at + SETTLE if woke_at else (active and now.hour >= FALLBACK_HOUR)
            else:
                ready = now >= _at(now, h["at"])
            if not ready:
                continue
            h["asked"], h["asked_at"], h["pending_home"] = today, now.strftime("%Y-%m-%dT%H:%M"), False
            out.append(dict(h))
        if out:
            _save(items)
    return out


def give_up(now: datetime) -> None:
    """Asked a few hours ago, never answered and not done: treat it as "later"."""
    with _lock:
        items = _load()
        changed = False
        for h in items:
            try:
                asked_at = datetime.strptime(h.get("asked_at") or "", "%Y-%m-%dT%H:%M")
            except ValueError:
                continue
            if h.get("asked") == _today(now) and h.get("done") != _today(now) and not h.get("pending_home") \
                    and h.get("reminded") != _today(now) and now >= asked_at + GIVE_UP_AFTER:
                h["pending_home"] = True
                changed = True
        if changed:
            _save(items)


def home_reminders(now: datetime, arrived: bool, at_home: bool) -> list[dict]:
    """Habits to nag about now: on arriving home, or from the evening if he is home. Each fires once."""
    out = []
    with _lock:
        items = _load()
        for h in items:
            if not h.get("pending_home") or h.get("done") == _today(now):
                continue
            if arrived or (at_home and now.hour >= EVENING_FROM):
                h["pending_home"], h["reminded"] = False, _today(now)
                out.append(dict(h))
        if out:
            _save(items)
    return out
