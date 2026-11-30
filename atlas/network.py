"""Staying in touch: who is overdue a message, and what you said you would ask them.

Three jobs, all keyed on a person's name so this sits alongside people.py rather than duplicating it
(people.py is who someone *is*; this is the state of the relationship).

  - a cadence per person ("every two weeks"), so falling behind can be noticed
  - a last-contact date, which is what makes the cadence mean anything
  - follow-ups: a thing you meant to ask someone, optionally after a date ("ask Jack how the
    conference went" -> due the day it ends)

Last contact is the hard part, because a laptop cannot see your phone calls. Three things set it:
telling Atlas outright ("I called Kevin"), Atlas sending something on your behalf (it knows it
just messaged them), and the date on a reply if mail is connected. Anything it cannot see, it does
not guess at -- an unknown last-contact date means the person simply is not nudged about.
"""
from __future__ import annotations
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timedelta

from .config import DATA

log = logging.getLogger("atlas.network")

PATH = DATA / "network.json"
_lock = threading.Lock()
FMT = "%Y-%m-%d"
DEFAULT_CADENCE = 21          # days, when he says "keep in touch with X" without saying how often
NUDGE_GAP_DAYS = 3            # don't nag about the same person more often than this


def _load() -> dict:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, PATH)


def _key(name: str) -> str:
    return (name or "").strip().lower()


def _entry(d: dict, name: str) -> dict:
    """The record for a person, created on demand. Keeps the spelling he actually used."""
    k = _key(name)
    e = d.get(k)
    if e is None:
        e = {"name": name.strip(), "cadence_days": None, "last_contact": None,
             "last_nudged": None, "follow_ups": []}
        d[k] = e
    return e


def _date(s: str | None) -> datetime | None:
    try:
        return datetime.strptime(s, FMT) if s else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ cadence and contact
def set_cadence(name: str, every_days: int = DEFAULT_CADENCE) -> tuple[bool, str]:
    """Start watching a relationship. every_days is how long may pass before it is worth a nudge."""
    if not (name or "").strip():
        return False, "who?"
    days = max(1, int(every_days or DEFAULT_CADENCE))
    with _lock:
        d = _load()
        e = _entry(d, name)
        e["cadence_days"] = days
        # Without a starting point the first nudge would fire immediately, which is wrong:
        # assume he is up to date with someone at the moment he asks to be reminded about them.
        if not e.get("last_contact"):
            e["last_contact"] = datetime.now().strftime(FMT)
        _save(d)
    return True, f"watching {name.strip()}, every {days} days"


def stop_watching(name: str) -> bool:
    with _lock:
        d = _load()
        e = d.get(_key(name))
        if not e:
            return False
        e["cadence_days"] = None
        _save(d)
        return True


def log_contact(name: str, how: str = "", when: datetime | None = None) -> tuple[bool, str]:
    """Record that they were in touch. Resets the clock and clears any "you're overdue" state."""
    if not (name or "").strip():
        return False, "who?"
    stamp = (when or datetime.now()).strftime(FMT)
    with _lock:
        d = _load()
        e = _entry(d, name)
        e["last_contact"] = stamp
        e["last_nudged"] = None
        if how.strip():
            e["last_contact_how"] = how.strip()[:60]
        _save(d)
    log.info("contact logged with %s (%s)", name.strip(), how or "unspecified")
    return True, f"noted, last spoke to {name.strip()} on {stamp}"


def overdue(now: datetime | None = None) -> list[dict]:
    """Everyone past their cadence, worst first. Silent about anyone with no cadence set."""
    now = now or datetime.now()
    out = []
    with _lock:
        d = _load()
        changed = False
        for e in d.values():
            cad = e.get("cadence_days")
            last = _date(e.get("last_contact"))
            if not cad or not last:
                continue
            days = (now - last).days
            if days < cad:
                continue
            nudged = _date(e.get("last_nudged"))
            if nudged and (now - nudged).days < NUDGE_GAP_DAYS:
                continue                      # already mentioned recently; don't nag
            e["last_nudged"] = now.strftime(FMT)
            changed = True
            out.append({"name": e["name"], "days_since": days, "cadence_days": cad,
                        "how": e.get("last_contact_how", "")})
        if changed:
            _save(d)
    return sorted(out, key=lambda x: -x["days_since"])


def standing(now: datetime | None = None) -> list[dict]:
    """Where every watched relationship stands, without marking anything as nudged."""
    now = now or datetime.now()
    out = []
    for e in _load().values():
        last = _date(e.get("last_contact"))
        out.append({"name": e["name"], "cadence_days": e.get("cadence_days"),
                    "last_contact": e.get("last_contact"),
                    "days_since": (now - last).days if last else None,
                    "open_follow_ups": len([f for f in e.get("follow_ups", []) if not f.get("done")])})
    return sorted(out, key=lambda x: (x["days_since"] is None, -(x["days_since"] or 0)))


# ------------------------------------------------------------------ follow-ups
def add_follow_up(name: str, text: str, due: datetime | None = None) -> tuple[bool, str]:
    """Something to ask someone, optionally not until a date ("after his conference on Friday")."""
    if not (name or "").strip() or not (text or "").strip():
        return False, "need a person and something to ask them"
    item = {"id": uuid.uuid4().hex[:8], "text": text.strip(),
            "due": due.strftime(FMT) if due else None,
            "added": datetime.now().strftime(FMT), "done": False}
    with _lock:
        d = _load()
        _entry(d, name)["follow_ups"].append(item)
        _save(d)
    when = f" on {item['due']}" if item["due"] else ""
    log.info("follow-up for %s%s: %s", name.strip(), when, text.strip()[:60])
    return True, f"noted{when}"


def due_follow_ups(now: datetime | None = None) -> list[dict]:
    """Follow-ups ready to raise: no date, or the date has arrived. Each is raised once."""
    now = now or datetime.now()
    today = now.strftime(FMT)
    out = []
    with _lock:
        d = _load()
        changed = False
        for e in d.values():
            for f in e.get("follow_ups", []):
                if f.get("done") or f.get("raised") == today:
                    continue
                due = _date(f.get("due"))
                if due and due > now:
                    continue
                f["raised"] = today
                changed = True
                out.append({"id": f["id"], "name": e["name"], "text": f["text"], "due": f.get("due")})
        if changed:
            _save(d)
    return out


def open_follow_ups(name: str = "") -> list[dict]:
    """Everything still outstanding, for "what was I meant to ask people"."""
    out = []
    for e in _load().values():
        if name and _key(name) not in _key(e["name"]):
            continue
        for f in e.get("follow_ups", []):
            if not f.get("done"):
                out.append({"id": f["id"], "name": e["name"], "text": f["text"], "due": f.get("due")})
    return out


def complete(which: str) -> tuple[bool, str]:
    """Tick one off, by its id or by matching the text (or the person's name)."""
    q = (which or "").strip().lower()
    if not q:
        return False, "which one?"
    with _lock:
        d = _load()
        for e in d.values():
            for f in e.get("follow_ups", []):
                if f.get("done"):
                    continue
                if q == f["id"] or q in f["text"].lower() or q in e["name"].lower():
                    f["done"] = True
                    f["done_on"] = datetime.now().strftime(FMT)
                    # Asking them something is contact, so the cadence clock resets too.
                    e["last_contact"] = f["done_on"]
                    e["last_nudged"] = None
                    _save(d)
                    return True, f"done: {f['text']}"
    return False, "nothing matching that is outstanding"


def forget(name: str) -> bool:
    with _lock:
        d = _load()
        if d.pop(_key(name), None) is None:
            return False
        _save(d)
        return True


# ------------------------------------------------------------------ the brief
def brief(now: datetime | None = None) -> dict:
    """Everything worth saying about the people in his life right now.

    Used for the spoken brief when he gets home, so it marks things as raised: whatever comes back
    here has been reported, and won't be repeated tomorrow.
    """
    now = now or datetime.now()
    return {"overdue": overdue(now), "follow_ups": due_follow_ups(now),
            "watching": len([e for e in _load().values() if e.get("cadence_days")])}


def has_anything(now: datetime | None = None) -> bool:
    """Cheap check with no side effects, so the scheduler can skip a brief with nothing in it."""
    now = now or datetime.now()
    d = _load()
    today = now.strftime(FMT)
    for e in d.values():
        cad, last = e.get("cadence_days"), _date(e.get("last_contact"))
        if cad and last and (now - last).days >= cad:
            nudged = _date(e.get("last_nudged"))
            if not nudged or (now - nudged).days >= NUDGE_GAP_DAYS:
                return True
        for f in e.get("follow_ups", []):
            if f.get("done") or f.get("raised") == today:
                continue
            due = _date(f.get("due"))
            if not due or due <= now:
                return True
    return False
