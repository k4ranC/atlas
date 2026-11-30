"""Atlas's own reminders: things it will *say* at a given time, plus push to the phone."""
from __future__ import annotations
import json
import logging
import threading
import uuid
from datetime import datetime

from .config import DATA

log = logging.getLogger("atlas.reminders")
PATH = DATA / "reminders.json"
_lock = threading.Lock()


def _load() -> list[dict]:
    if not PATH.exists():
        return []
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")


def add(text: str, when: datetime, repeat: str | None = None, mode: str = "say") -> dict:
    """repeat: None | 'daily' | 'weekdays' | 'weekly'.
    mode: 'say' speaks it once; 'alarm' keeps ringing until you answer."""
    with _lock:
        items = _load()
        item = {"id": uuid.uuid4().hex[:8], "text": text, "when": when.strftime("%Y-%m-%dT%H:%M"), "repeat": repeat,
                "mode": mode, "created": datetime.now().strftime("%Y-%m-%dT%H:%M")}
        items.append(item)
        _save(items)
        return item


def list_all() -> list[dict]:
    return sorted(_load(), key=lambda r: r["when"])


def cancel(reminder_id: str) -> bool:
    if not reminder_id.strip():  # an empty prefix would match (and delete) every reminder
        return False
    with _lock:
        items = _load()
        new = [r for r in items if r["id"] != reminder_id and not r["text"].lower().startswith(reminder_id.lower())]
        _save(new)
        return len(new) != len(items)


def pop_due(now: datetime | None = None) -> list[dict]:
    """Return reminders that are due and advance/remove them."""
    now = now or datetime.now()
    due = []
    with _lock:
        items = _load()
        keep = []
        for r in items:
            when = datetime.strptime(r["when"], "%Y-%m-%dT%H:%M")
            if when <= now:
                due.append(r)
                nxt = _next(when, r.get("repeat"), now)
                if nxt:
                    r["when"] = nxt.strftime("%Y-%m-%dT%H:%M")
                    keep.append(r)
            else:
                keep.append(r)
        _save(keep)
    return due


def _next(when: datetime, repeat: str | None, now: datetime) -> datetime | None:
    from datetime import timedelta
    if not repeat:
        return None
    step = {"daily": 1, "weekdays": 1, "weekly": 7}.get(repeat, 0)
    if not step:
        return None
    nxt = when
    while nxt <= now or (repeat == "weekdays" and nxt.weekday() >= 5):
        nxt += timedelta(days=step)
    return nxt
