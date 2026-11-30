"""The modules he is taking, as data rather than as a paragraph in a memory file.

Everything else the desk shows already existed as a store: deadlines, notes, study time, habits.
Courses did not. They were a sentence in his memory -- "COMP3270 High-performance Computing,
COMP3620 Neural Networks..." -- which is fine for Atlas to read aloud and useless for drawing a
card with a progress bar on it.

Progress is deliberately not a number he has to maintain. A module's progress is how much of its
known work is behind him: the deadlines marked done, against all of them. If a module has no
deadlines yet it has no progress bar, which is honest -- a bar sitting at 0% all term says
nothing except that nobody has typed anything in.
"""
from __future__ import annotations
import json
import logging
import os
import re
import threading
from datetime import datetime

from .config import DATA

log = logging.getLogger("atlas.courses")

PATH = DATA / "courses.json"
_lock = threading.Lock()

# Enough colours that no two of his modules collide, chosen to sit on a dark background without
# shouting. Assigned on creation and then kept, so a card does not change colour as the list grows.
PALETTE = ["#1ee3c1", "#22c9ff", "#ffb347", "#c084fc", "#ff6b9d", "#7dd87d", "#ff8c63", "#6ea8fe"]


def _load() -> list[dict]:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    try:
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, PATH)
    except OSError:
        log.debug("could not save courses", exc_info=True)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _match(item: dict, ref: str) -> bool:
    """A module can be named by its code, its full title, or whatever he actually calls it."""
    r = _slug(ref)
    if not r:
        return False
    return r in (_slug(item.get("code")), _slug(item.get("name")), _slug(item.get("short"))) \
        or r in _slug(item.get("name"))


def find(ref: str) -> dict | None:
    for it in _load():
        if _match(it, ref):
            return it
    return None


def add(name: str, code: str = "", short: str = "", lecturer: str = "", semester: str = "",
        credits: str = "", room: str = "") -> dict:
    """Start tracking a module. Re-adding one updates the fields given and leaves the rest."""
    with _lock:
        items = _load()
        existing = next((i for i in items if _match(i, code or name)), None)
        if existing:
            for k, v in (("name", name), ("code", code), ("short", short), ("lecturer", lecturer),
                         ("semester", semester), ("credits", credits), ("room", room)):
                if v:
                    existing[k] = v
            _save(items)
            return existing
        item = {"id": _slug(code or name)[:24] or f"m{len(items)}",
                "name": name.strip(), "code": code.strip().upper(), "short": short.strip(),
                "lecturer": lecturer.strip(), "semester": semester.strip(),
                "credits": credits.strip(), "room": room.strip(),
                "colour": PALETTE[len(items) % len(PALETTE)],
                "added": datetime.now().strftime("%Y-%m-%d")}
        items.append(item)
        _save(items)
    log.info("tracking module %s (%s)", item["name"], item["code"] or "no code")
    return item


def update(ref: str, **fields) -> dict | None:
    with _lock:
        items = _load()
        it = next((i for i in items if _match(i, ref)), None)
        if not it:
            return None
        for k, v in fields.items():
            if v not in (None, ""):
                it[k] = v
        _save(items)
        return it


def remove(ref: str) -> bool:
    with _lock:
        items = _load()
        keep = [i for i in items if not _match(i, ref)]
        if len(keep) == len(items):
            return False
        _save(keep)
        return True


def all_courses(with_progress: bool = True) -> list[dict]:
    """Every module, each with how much of its work is behind him and what is next."""
    items = [dict(i) for i in _load()]
    if not with_progress:
        return items
    try:
        from . import student
        done = student.list_deadlines(days=400, include_done=True)
        live = student.list_deadlines(days=400)
    except Exception:
        log.debug("could not read deadlines for course progress", exc_info=True)
        return items
    for it in items:
        mine = [d for d in done if _match(it, d.get("module", ""))]
        finished = [d for d in mine if d.get("done")]
        it["pieces"] = len(mine)
        it["finished"] = len(finished)
        # Marks beat counting: where weights are known, progress is the share of the module mark
        # already behind him, so a finished 5% exercise does not read as half the module.
        total = sum(d.get("weight") or 0 for d in mine)
        if total > 0:
            it["marks_done"] = round(sum(d.get("weight") or 0 for d in finished))
            it["marks_total"] = round(total)
            it["progress"] = round(100 * it["marks_done"] / total)
        else:
            # No work recorded means no bar: a module permanently at nought says nothing true.
            it["progress"] = round(100 * len(finished) / len(mine)) if mine else None
        it["undated"] = sum(1 for d in mine if not d.get("done") and not d.get("due_iso"))
        nxt = sorted((d for d in live if _match(it, d.get("module", "")) and d.get("due_iso")),
                     key=lambda d: d.get("due_iso", ""))
        it["next"] = nxt[0] if nxt else None
    return items


def seed(modules: list[dict]) -> int:
    """Fill an empty store in one go. Does nothing if he already has modules tracked."""
    if _load():
        return 0
    for m in modules:
        add(**m)
    return len(modules)
