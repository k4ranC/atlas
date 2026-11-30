"""Grades, topics, goals, projects, trips and ideas in one small store.

The desk already knew deadlines, notes and habits. These are the pieces it was missing, kept in one
list on purpose: every item is {kind, title, module, value, weight, parent, area, date, note}, and
what `value` means depends on the kind. One shape means one set of tools and one endpoint.

    grade   value = mark out of 100, weight = % of the module it counts for
    topic   value = confidence 1 (lost) to 5 (could teach it), module = which module it belongs to
    goal    value = progress 0-100, parent = id of the project it serves
    project area = the part of life it sits in (study, health, money, ...)
    trip    date = when, note = itinerary and places
    idea    note = the thing, captured in one line and sorted later
    update  something new on Minerva or in the Leeds inbox: area = minerva|email, note = the detail
"""
from __future__ import annotations
import json
import logging
import threading
import uuid
from datetime import datetime

from .config import DATA

log = logging.getLogger("atlas.planner")
PATH = DATA / "planner.json"
_lock = threading.Lock()
KINDS = ("grade", "topic", "goal", "project", "trip", "idea", "update")


def _load() -> list[dict]:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    PATH.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


def _module(name: str) -> str:
    if not (name or "").strip():
        return ""
    from . import courses
    c = courses.find(name)
    return c["name"] if c else name.strip()


def add(kind: str, title: str, module: str = "", value: float | None = None, weight: float = 0,
        parent: str = "", area: str = "", date: str = "", note: str = "") -> dict:
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    item = {"id": uuid.uuid4().hex[:6], "kind": kind, "title": title.strip(), "module": _module(module),
            "value": value, "weight": float(weight or 0), "parent": parent.strip(), "area": area.strip(),
            "date": date.strip(), "note": note.strip(), "done": False,
            "added": datetime.now().strftime("%Y-%m-%dT%H:%M")}
    with _lock:
        items = _load()
        items.append(item)
        _save(items)
    return item


def find(ref: str) -> dict | None:
    """By id, else by words in the title, newest match first."""
    ref_l = (ref or "").strip().lower()
    items = _load()
    for x in items:
        if x["id"] == ref_l:
            return x
    for x in reversed(items):
        if ref_l and ref_l in x["title"].lower():
            return x
    return None


def update(ref: str, **fields) -> dict | None:
    with _lock:
        items = _load()
        x = next((i for i in items if i["id"] == (ref or "").strip().lower()), None) or \
            next((i for i in reversed(items) if ref and ref.strip().lower() in i["title"].lower()), None)
        if not x:
            return None
        for k, v in fields.items():
            if k in ("title", "value", "weight", "parent", "area", "date", "note", "done") and v is not None:
                x[k] = v
        if fields.get("module"):
            x["module"] = _module(fields["module"])
        _save(items)
        return x


def remove(ref: str) -> dict | None:
    with _lock:
        items = _load()
        x = next((i for i in items if i["id"] == (ref or "").strip().lower()), None) or \
            next((i for i in reversed(items) if ref and ref.strip().lower() in i["title"].lower()), None)
        if not x:
            return None
        _save([i for i in items if i is not x])
        return x


def list_items(kind: str = "", module: str = "") -> list[dict]:
    mod = _module(module)
    return [x for x in _load() if (not kind or x["kind"] == kind) and (not mod or x["module"] == mod)]


# ------------------------------------------------------------------ what the desk draws
def grades() -> dict:
    """Per-module weighted average of the marks recorded so far, and the degree average over them.

    A module's average is over the work marked, not the whole module: 70 on a 10% piece is a 70
    average, not a 7. The degree average weights modules by credits where the module list has them.
    """
    from . import courses
    mods = {}
    for g in list_items("grade"):
        m = mods.setdefault(g["module"] or "Unfiled", {"marks": [], "weight": 0.0, "points": 0.0})
        w = g["weight"] or 0
        m["marks"].append({"id": g["id"], "title": g["title"], "mark": g["value"], "weight": w})
        m["weight"] += w
        m["points"] += (g["value"] or 0) * (w or 1)
        m["_n"] = m.get("_n", 0) + (w or 1)
    credits = {c["name"]: float(c.get("credits") or 0) or 0 for c in courses.all_courses(with_progress=False)}
    out, tot, wsum = [], 0.0, 0.0
    for name, m in mods.items():
        avg = round(m["points"] / m["_n"], 1) if m.get("_n") else None
        out.append({"module": name, "average": avg, "marked_weight": round(m["weight"]), "marks": m["marks"]})
        if avg is not None:
            c = credits.get(name) or 1
            tot += avg * c
            wsum += c
    return {"modules": out, "degree": round(tot / wsum, 1) if wsum else None}


def overview() -> dict:
    items = _load()
    topics = [x for x in items if x["kind"] == "topic"]
    return {"grades": grades(),
            "topics": topics,
            "goals": [x for x in items if x["kind"] == "goal"],
            "projects": [x for x in items if x["kind"] == "project"],
            "trips": sorted((x for x in items if x["kind"] == "trip"), key=lambda x: x["date"] or "9999"),
            "ideas": [x for x in items if x["kind"] == "idea" and not x.get("done")][-20:],
            "updates": [x for x in reversed(items) if x["kind"] == "update"][:15]}
