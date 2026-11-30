"""The people in the user's life: who they are, and how their names are spelled.

Two jobs in one place. It is the memory of who someone is ("Sam, girlfriend, studies film"), and it feeds those names to the speech recogniser as hints, so a person Atlas
learns about today is transcribed correctly tomorrow instead of coming back as a near-miss.
"""
from __future__ import annotations
import json
import logging
import os
import threading
from datetime import datetime

from .config import DATA

log = logging.getLogger("atlas.people")

PEOPLE = DATA / "people.json"
_lock = threading.Lock()
_cache: tuple[float, dict] | None = None


def all() -> dict:
    """Everyone on file, cached until the file changes underneath us."""
    global _cache
    try:
        stamp = PEOPLE.stat().st_mtime
    except OSError:
        return {}
    if _cache and _cache[0] == stamp:
        return _cache[1]
    try:
        db = json.loads(PEOPLE.read_text(encoding="utf-8"))
        db = db if isinstance(db, dict) else {}
    except Exception:
        return {}
    _cache = (stamp, db)
    return db


def _write(db: dict) -> None:
    global _cache
    PEOPLE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PEOPLE.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, PEOPLE)
    _cache = None


def add(name: str, relation: str = "", notes: str = "") -> tuple[bool, str]:
    """Record or update someone. Re-recording keeps whatever the new call leaves blank."""
    name = (name or "").strip()
    if not name:
        return False, "no name given"
    with _lock:
        db = all().copy()
        who = dict(db.get(name) or {})
        if relation.strip():
            who["relation"] = relation.strip()
        if notes.strip():
            existing = who.get("notes", "")
            who["notes"] = f"{existing}; {notes.strip()}" if existing and notes.strip() not in existing else notes.strip()
        who.setdefault("added", datetime.now().strftime("%Y-%m-%d"))
        who["updated"] = datetime.now().strftime("%Y-%m-%d")
        db[name] = who
        _write(db)
    log.info("learned person: %s (%s)", name, who.get("relation", "no relation given"))
    return True, f"{name}: {who.get('relation') or 'noted'}"


def forget(name: str) -> bool:
    with _lock:
        db = all().copy()
        if name not in db:
            return False
        del db[name]
        _write(db)
    return True


def names() -> list[str]:
    """Just the names, for biasing the speech recogniser."""
    out = []
    for full in all():
        out.append(full)
        first = full.split()[0]
        if first != full:
            out.append(first)          # people are usually spoken about by first name alone
    return out
