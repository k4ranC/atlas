"""Rules that fire on something happening, rather than on the clock.

Everything else proactive in Atlas is timed: the morning brief, habit nudges, meeting warnings.
This is the other kind -- "when mail arrives from my professor, tell me", "if a new lecture turns
up in my timetable, say so". Nothing is scheduled; the rule waits until the world changes.

Each rule remembers the ids it has already seen, so the same email cannot announce itself twice,
and a rule added today does not immediately fire for everything that already existed. The first
poll after a rule is created is a silent one: it records what is there and announces nothing.
"""
from __future__ import annotations
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta

from .config import DATA

log = logging.getLogger("atlas.watch")

PATH = DATA / "watches.json"
_lock = threading.Lock()
MAX_SEEN = 400              # ids kept per rule; plenty to stop a repeat, small enough to store
MAX_ANNOUNCE = 3            # never announce more than this from one poll, however much arrived
KINDS = ("mail", "calendar")


def _load() -> dict:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d: dict) -> None:
    try:
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, PATH)
    except OSError:
        log.debug("could not save watches", exc_info=True)


def add(kind: str, match: str, say: str = "", account: str = "") -> tuple[bool, str]:
    """Start watching. kind: mail | calendar. match: who or what to look for."""
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        return False, f"I can watch {' or '.join(KINDS)}, not {kind!r}"
    if not (match or "").strip():
        return False, "what should I look for?"
    rule = {"id": uuid.uuid4().hex[:6], "kind": kind, "match": match.strip(),
            "say": (say or "").strip(), "account": (account or "").strip(),
            "added": datetime.now().strftime("%Y-%m-%d %H:%M"), "seen": [], "primed": False,
            "fired": 0}
    with _lock:
        d = _load()
        d.setdefault("rules", []).append(rule)
        _save(d)
    log.info("watching %s for %r", kind, match)
    return True, f"watching {kind} for {match.strip()}"


def remove(which: str) -> bool:
    q = (which or "").strip().lower()
    with _lock:
        d = _load()
        rules = d.get("rules", [])
        keep = [r for r in rules if r["id"] != q and q not in r["match"].lower()]
        if len(keep) == len(rules):
            return False
        d["rules"] = keep
        _save(d)
        return True


def all_rules() -> list[dict]:
    return [{k: v for k, v in r.items() if k != "seen"} for r in _load().get("rules", [])]


def _matches(rule: dict, text: str) -> bool:
    """Substring, case-insensitive, unless the rule is written as /a regex/."""
    m = rule["match"]
    if len(m) > 2 and m.startswith("/") and m.endswith("/"):
        try:
            return bool(re.search(m[1:-1], text, re.I))
        except re.error:
            return False
    return m.lower() in text.lower()


def poll() -> list[dict]:
    """Check every rule. Returns what is worth announcing; marks it seen so it is said once."""
    with _lock:
        d = _load()
        rules = d.get("rules", [])
        if not rules:
            return []

    hits: list[dict] = []
    changed = False
    for rule in rules:
        try:
            found = _check_mail(rule) if rule["kind"] == "mail" else _check_calendar(rule)
        except Exception as e:
            # One line, not a traceback: a source being down (Outlook hung, a sign-in expired) is
            # reported once per poll per rule, and the full trace was filling the log until it held
            # only a few hours of history -- which is the thing you need when diagnosing anything.
            log.warning("watch %s (%s) could not run: %s", rule["id"], rule["kind"], str(e)[:120] or type(e).__name__)
            log.debug("watch %s trace", rule["id"], exc_info=True)
            continue
        seen = set(rule.get("seen") or [])
        fresh = [f for f in found if f["id"] not in seen]
        if not fresh:
            continue
        rule["seen"] = (list(seen) + [f["id"] for f in fresh])[-MAX_SEEN:]
        changed = True
        # The first look records what already exists without saying any of it: a rule added now
        # is about what happens next, not about everything that happened before.
        if not rule.get("primed"):
            rule["primed"] = True
            log.info("watch %s primed with %d existing item(s)", rule["id"], len(fresh))
            continue
        rule["fired"] = rule.get("fired", 0) + len(fresh)
        for f in fresh[:MAX_ANNOUNCE]:
            hits.append({"rule": rule["id"], "kind": rule["kind"], "match": rule["match"],
                         "say": rule.get("say", ""), **f})

    if changed:
        with _lock:
            cur = _load()
            by_id = {r["id"]: r for r in rules}
            for r in cur.get("rules", []):
                if r["id"] in by_id:
                    r["seen"] = by_id[r["id"]]["seen"]
                    r["primed"] = by_id[r["id"]]["primed"]
                    r["fired"] = by_id[r["id"]].get("fired", 0)
            _save(cur)
    return hits


def _check_mail(rule: dict) -> list[dict]:
    """Recent mail whose sender or subject matches. Only the last day, so this stays cheap."""
    from .config import CONFIG
    acct = (rule.get("account") or "").lower()
    out = []
    accounts = CONFIG.get("accounts", {}) or {}

    if accounts.get("google_enabled") and acct in ("", "gmail", "google"):
        from .integrations import google
        for m in google.gmail_search("newer_than:1d", limit=15):
            out.append({"id": f"g{m.get('id')}", "from": m.get("from", ""), "subject": m.get("subject", ""),
                        "where": "Gmail"})
    if accounts.get("icloud_enabled") and acct in ("", "icloud"):
        from .integrations import icloud
        for m in icloud.mail_search("", limit=15, days=1):
            out.append({"id": f"i{m.get('uid')}", "from": m.get("from", ""), "subject": m.get("subject", ""),
                        "where": "iCloud"})
    if accounts.get("outlook_enabled") and acct not in ("gmail", "google", "icloud"):
        from .integrations import outlook
        for m in outlook.search_mail("", rule.get("account") or None, 1, 15, False):
            out.append({"id": f"o{m.get('id')}", "from": m.get("from", ""), "subject": m.get("subject", ""),
                        "where": "Outlook"})
    return [m for m in out if _matches(rule, f"{m['from']} {m['subject']}")]


def _check_calendar(rule: dict) -> list[dict]:
    """Events appearing in the next fortnight that match."""
    from .integrations import calendars as cal
    now = datetime.now()
    out = []
    for e in cal.upcoming(start=now, end=now + timedelta(days=14), max_age=300):
        text = f"{e.get('title', '')} {e.get('source', '')} {e.get('location', '')}"
        if _matches(rule, text):
            out.append({"id": f"c{e.get('start', '')}|{(e.get('title') or '')[:40]}",
                        "title": e.get("title", ""), "start": e.get("start", ""),
                        "where": e.get("location", "")})
    return out


def describe(hit: dict) -> str:
    """One spoken line for something that fired."""
    if hit.get("say"):
        return hit["say"]
    if hit["kind"] == "mail":
        who = (hit.get("from") or "someone").split("<")[0].strip().strip('"')
        subj = (hit.get("subject") or "").strip()
        return f"Mail from {who}" + (f", {subj}" if subj else "") + "."
    when = (hit.get("start") or "")[11:16]
    return f"A new calendar entry: {hit.get('title', 'something')}" + (f" at {when}" if when else "") + "."
