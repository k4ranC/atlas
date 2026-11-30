"""Student toolkit: a deadline tracker and quick notes, both filed by module.

Modules come from the same list as the study timer (config study.modules), so "HPC", "the project" and
"neural nets" all land on the real module name.
"""
from __future__ import annotations
import json
import logging
import threading
import uuid
from datetime import datetime, timedelta

from .config import DATA
from . import courses, study

log = logging.getLogger("atlas.student")
PATH = DATA / "student.json"
_lock = threading.Lock()
FMT = "%Y-%m-%dT%H:%M"

# Spoken nudges before a deadline: (label, hours before). Each fires once per deadline.
NUDGES = (("3d", 72), ("1d", 24), ("3h", 3))


def _load() -> dict:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("deadlines", [])
    d.setdefault("notes", [])
    for x in d["deadlines"]:
        x["module"] = _module(x["module"])  # an old nickname still lands on the module's card
    return d


def _save(d: dict) -> None:
    PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def _module(name: str) -> str:
    c = courses.find(name)  # the desk's module list wins, so a code or nickname always reaches its card
    return c["name"] if c else study.canonical(name, study.DEFAULT_MODULES)


def _parse_due(due: str) -> datetime:
    """A date alone means the end of that day, which is when a deadline that just says "Friday" is really due."""
    due = due.strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(due, fmt)
        except ValueError:
            pass
    return datetime.strptime(due[:10], "%Y-%m-%d").replace(hour=23, minute=59)


def _view(x: dict) -> dict:
    weight = x.get("weight") or 0
    if not x["due"]:  # set but not dated yet: shown last, never nudged
        return {"id": x["id"], "module": x["module"], "title": x["title"], "kind": x.get("kind", "coursework"),
                "due": "date TBC", "due_iso": "", "when": "done" if x.get("done") else "date to be confirmed",
                "done": bool(x.get("done")), "weight": weight}
    due = datetime.strptime(x["due"], FMT)
    left = due - datetime.now()
    hours = left.total_seconds() / 3600
    if x.get("done"):
        when = "done"
    elif hours < 0:
        when = f"overdue by {_span(-hours)}"
    else:
        when = f"due in {_span(hours)}"
    return {"id": x["id"], "module": x["module"], "title": x["title"], "kind": x.get("kind", "coursework"),
            "due": due.strftime("%a %d %b, %I:%M %p").replace(" 0", " "), "due_iso": x["due"], "when": when, "done": bool(x.get("done")), "weight": weight}


def _span(hours: float) -> str:
    if hours < 1:
        return f"{max(1, round(hours * 60))} minutes"
    if hours < 48:
        return f"{round(hours)} hours"
    return f"{round(hours / 24)} days"


# ------------------------------------------------------------------ deadlines
def add_deadline(module: str, title: str, due: str = "", kind: str = "coursework", weight: float = 0) -> dict:
    """due may be empty for work whose date is not posted yet. weight is its share of the module mark, in %."""
    when = _parse_due(due) if (due or "").strip() else None
    with _lock:
        d = _load()
        item = {"id": uuid.uuid4().hex[:6], "module": _module(module), "title": title.strip(),
                "due": when.strftime(FMT) if when else "", "weight": float(weight or 0),
                "kind": (kind or "coursework").strip().lower(), "done": False, "nudged": [],
                "added": datetime.now().strftime(FMT)}
        # a nudge for a window already gone would fire the moment it is saved
        hours = (when - datetime.now()).total_seconds() / 3600 if when else 1e9
        item["nudged"] = [label for label, h in NUDGES if hours <= h]
        d["deadlines"].append(item)
        _save(d)
        return _view(item)


def list_deadlines(days: float = 30, module: str = "", include_done: bool = False) -> list[dict]:
    """Open deadlines soonest first: everything overdue plus whatever falls in the next `days`."""
    mod = _module(module) if module.strip() else ""
    horizon = datetime.now() + timedelta(days=float(days))
    with _lock:
        d = _load()
    rows = [x for x in d["deadlines"]
            if (include_done or not x.get("done")) and (not mod or x["module"] == mod)
            and (not x["due"] or datetime.strptime(x["due"], FMT) <= horizon)]
    return [_view(x) for x in sorted(rows, key=lambda x: x["due"] or "9999")]


def _find(d: dict, ref: str) -> dict | None:
    """By id, else by words in the title (most recent open match), so "mark the HPC coursework done" works."""
    ref_l = ref.strip().lower()
    for x in d["deadlines"]:
        if x["id"] == ref_l:
            return x
    words = [w for w in ref_l.replace("-", " ").split() if len(w) > 2]
    best, best_score = None, 0
    for x in reversed(d["deadlines"]):
        hay = f"{x['title']} {x['module']}".lower()
        score = sum(w in hay for w in words)
        if score > best_score or (score == best_score and score and best and best.get("done") and not x.get("done")):
            best, best_score = x, score
    return best if best_score else None


def complete_deadline(ref: str, done: bool = True) -> dict | None:
    with _lock:
        d = _load()
        x = _find(d, ref)
        if not x:
            return None
        x["done"] = bool(done)
        _save(d)
        return _view(x)


def remove_deadline(ref: str) -> dict | None:
    with _lock:
        d = _load()
        x = _find(d, ref)
        if not x:
            return None
        d["deadlines"].remove(x)
        _save(d)
        return _view(x)


def due_nudges(now: datetime | None = None) -> list[str]:
    """Nudges that have come due and not yet been spoken, marked as spoken. Called by the scheduler."""
    now = now or datetime.now()
    out: list[str] = []
    with _lock:
        d = _load()
        changed = False
        for x in d["deadlines"]:
            if x.get("done") or not x["due"]:
                continue
            hours = (datetime.strptime(x["due"], FMT) - now).total_seconds() / 3600
            if hours < 0:
                continue
            fired = x.setdefault("nudged", [])
            for label, h in NUDGES:
                if hours <= h and label not in fired:
                    # a tighter window makes the looser ones redundant, so only the tightest is spoken
                    fired.extend(l for l, hh in NUDGES if hh >= h and l not in fired)
                    out.append(f"{x['title']} for {x['module']} is due in {_span(hours)}.")
                    changed = True
                    break
        if changed:
            _save(d)
    return out


# ------------------------------------------------------------------ notes
def add_note(module: str, text: str) -> dict:
    with _lock:
        d = _load()
        n = {"id": uuid.uuid4().hex[:6], "module": _module(module), "text": text.strip(), "at": datetime.now().strftime(FMT)}
        d["notes"].append(n)
        _save(d)
        return n


def find_notes(module: str = "", query: str = "", limit: int = 20) -> list[dict]:
    """Newest first. `query` matches any of its words in the note text."""
    mod = _module(module) if module.strip() else ""
    words = [w for w in query.lower().split() if len(w) > 1]
    with _lock:
        d = _load()
    rows = [n for n in d["notes"] if (not mod or n["module"] == mod) and (not words or any(w in n["text"].lower() for w in words))]
    return list(reversed(rows))[:max(1, int(limit))]


def delete_note(note_id: str) -> bool:
    with _lock:
        d = _load()
        before = len(d["notes"])
        d["notes"] = [n for n in d["notes"] if n["id"] != note_id.strip().lower()]
        if len(d["notes"]) == before:
            return False
        _save(d)
        return True
