"""All calendars in one place: Google, iCloud, and Outlook (work/school)."""
from __future__ import annotations
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from ..config import CONFIG, DATA

log = logging.getLogger("atlas.calendars")
PREFS = DATA / "calendar_prefs.json"
_prefs_cache: tuple[float, dict] = (-1.0, {})


_cache: dict[tuple, tuple[float, list[dict]]] = {}
HEALTH: dict[str, dict] = {}     # per source: when it last answered, and when it last failed and why

SOURCE_NAMES = {"google": "Google", "icloud": "iCloud", "outlook": "Outlook"}


def failing_sources() -> list[dict]:
    """Which calendar accounts are currently not answering, and why.

    A read that loses a whole account still returns the events it did get, so anything
    asking "what's on" must be told a source was missing - otherwise an empty day and a
    broken sign-in look exactly the same."""
    out = []
    for src, h in sorted(HEALTH.items()):
        if h.get("err") and (not h.get("ok") or h["err"] > h["ok"]):
            out.append({"source": SOURCE_NAMES.get(src, src), "reason": h.get("msg") or "not answering"})
    return out


def upcoming(start: datetime | None = None, end: datetime | None = None, hours: float = 24,
             max_age: float = 0, only: str = "") -> list[dict]:
    """max_age: seconds of staleness that are acceptable. The scheduler polls the same window every few
    minutes just to spot the next meeting, and hitting Google, iCloud and Outlook each time is wasteful;
    anything the user actually asked for passes 0 and always fetches live.
    only: a calendar name (substring). Returns just that calendar, including "quiet" ones that are otherwise left out."""
    start = start or datetime.now()
    end = end or start + timedelta(hours=hours)
    only = only.strip().lower()
    window = (start.replace(second=0, microsecond=0), end.replace(second=0, microsecond=0), only, _prefs_stamp())
    if max_age > 0:
        hit = _cache.get(window)
        if hit and time.time() - hit[0] < max_age:
            return hit[1]
    acc = CONFIG.get("accounts", {})
    jobs = []
    if acc.get("google_enabled"):
        from . import google
        if google.is_configured():
            jobs.append(("google", lambda: google.events(start, end)))
    if acc.get("icloud_enabled"):
        from . import icloud
        if icloud.is_configured():
            jobs.append(("icloud", lambda: icloud.events(start, end)))
    if acc.get("outlook_enabled"):
        from . import outlook
        jobs.append(("outlook", lambda: outlook.events(start, end)))
    out: list[dict] = []
    if not jobs:
        return out
    # No `with`: its exit waits for every thread, so one hung Outlook COM call would freeze the whole read.
    ex = ThreadPoolExecutor(max_workers=len(jobs))
    futs = {name: ex.submit(fn) for name, fn in jobs}
    deadline = time.time() + 25               # one shared budget, not 60s per source
    for name, f in futs.items():
        try:
            out.extend(f.result(timeout=max(0.1, deadline - time.time())))
            HEALTH[name] = {"ok": time.time(), "err": None, "msg": "", "since": None}
        except Exception as e:
            msg = str(e)[:200] or type(e).__name__    # a bare TimeoutError has no text
            log.warning("%s calendar failed: %s", name, msg)
            prev = HEALTH.get(name, {})
            HEALTH[name] = {"ok": prev.get("ok"), "err": time.time(), "msg": msg[:120],
                            "since": prev.get("since") if prev.get("err") else time.time()}
    ex.shutdown(wait=False)
    # de-duplicate the same meeting synced into two calendars, then apply the user's calendar selection
    seen, uniq = set(), []
    for e in sorted(out, key=lambda x: x["start"]):
        src = e.get("source", "")
        if only:
            if only not in _cal_name(src).lower() or not _allowed(src, quiet_ok=True):
                continue
        elif not _allowed(src):
            continue
        key = (e["title"].strip().lower(), e["start"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    _cache[window] = (time.time(), uniq)
    if len(_cache) > 16:                      # only a handful of windows are ever asked for
        _cache.pop(next(iter(_cache)))
    return uniq


def _cal_name(source: str) -> str:
    return source.split(":", 1)[1] if ":" in source else source


def _prefs() -> dict:
    """Calendars hidden or revealed by voice ("stop looking at X"). A file both Atlas processes read on
    every call, so a change applies at once instead of waiting for a restart like config.yaml does."""
    global _prefs_cache
    try:
        stamp = PREFS.stat().st_mtime
    except OSError:
        return {}
    if stamp != _prefs_cache[0]:
        try:
            _prefs_cache = (stamp, json.loads(PREFS.read_text(encoding="utf-8")))
        except Exception:
            _prefs_cache = (stamp, {})
    return _prefs_cache[1]


def _prefs_stamp() -> float:
    try:
        return PREFS.stat().st_mtime
    except OSError:
        return 0.0


def _quiet_names() -> list[str]:
    """config.yaml calendars.quiet, minus any the user has asked to see again, plus any they have asked to hide."""
    cfg = CONFIG.get("calendars", {}) or {}
    prefs = _prefs()
    shown = [str(x).lower() for x in (prefs.get("shown") or [])]
    quiet = [str(x).lower() for x in (cfg.get("quiet") or [])]
    quiet = [q for q in quiet if not any(s in q or q in s for s in shown)]
    return quiet + [str(x).lower() for x in (prefs.get("hidden") or [])]


def set_hidden(name: str, hidden: bool) -> list[str]:
    """Hide a calendar from every default read (still readable by name), or start showing it again.
    Returns the names now hidden. Stored in data/calendar_prefs.json, which config.yaml never touches."""
    name = name.strip().lower()
    prefs = dict(_prefs())
    hid = [x for x in prefs.get("hidden", []) if x != name]
    shown = [x for x in prefs.get("shown", []) if x != name]
    (hid if hidden else shown).append(name)
    prefs["hidden"], prefs["shown"] = hid, shown
    PREFS.write_text(json.dumps(prefs, indent=1), encoding="utf-8")
    return _quiet_names()


def _allowed(source: str, quiet_ok: bool = False) -> bool:
    """Honour config.yaml -> calendars.include / exclude (case-insensitive substring match on the calendar name).
    `quiet` calendars are ones the user does not want in their day (someone else's, or coursework that isn't theirs): left out
    of every default read, the screen and reminders, and only returned when asked for by name (quiet_ok).
    The quiet list is config.yaml's plus whatever the user has hidden or revealed by voice."""
    cfg = CONFIG.get("calendars", {}) or {}
    name = _cal_name(source).lower()
    include = [str(x).lower() for x in (cfg.get("include") or [])]
    exclude = [str(x).lower() for x in (cfg.get("exclude") or [])]
    quiet = _quiet_names()
    if any(x in name for x in exclude):
        return False
    if not quiet_ok and any(x in name for x in quiet):
        return False
    if include and not any(x in name for x in include):
        return False
    return True


def list_all_calendars() -> list[dict]:
    """Every calendar Atlas can see, with whether it is currently included. Use the names in config.yaml."""
    acc = CONFIG.get("accounts", {})
    found: list[tuple[str, str]] = []   # (account, calendar name)
    if acc.get("google_enabled"):
        from . import google
        if google.is_configured():
            try:
                found += [("google", n) for n in google.calendar_names()]
            except Exception as e:
                log.warning("google calendar list failed: %s", e)
    if acc.get("icloud_enabled"):
        from . import icloud
        if icloud.is_configured():
            try:
                found += [("icloud", n) for n in icloud.calendars()]
            except Exception as e:
                log.warning("icloud calendar list failed: %s", e)
    if acc.get("outlook_enabled"):
        from . import outlook
        try:
            found += [("outlook", n) for n in outlook.calendar_names()]
        except Exception as e:
            log.warning("outlook calendar list failed: %s", e)
    return [{"account": a, "name": n, "included": _allowed(f"{a}:{n}"),
             "on_request_only": _allowed(f"{a}:{n}", quiet_ok=True) and not _allowed(f"{a}:{n}")} for a, n in found]
