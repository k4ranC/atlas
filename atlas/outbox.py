"""Nothing leaves this machine until it has been seen and clicked.

Atlas used to send by reading a draft aloud and waiting for a "yes". For two lines of WhatsApp
that is fine. For an email to a professor it is not: you cannot see what it actually wrote, and
changing one word means dictating the whole thing again. Worse, a "yes" meant for something else
in the conversation sends it.

So sending is now two steps. The send tools stage a draft here and return; the draft appears on
screen with the text in an editable box and a Send button. Only a click, on the exact text shown,
dispatches it -- and the dispatch happens here, in the same process, not back through the model,
so what goes out is byte for byte what was on screen.

Drafts are held in memory only. A restart drops them, which is the right way round: an unsent
draft surviving a crash and going out later is worse than losing it.
"""
from __future__ import annotations
import logging
import threading
import time
import uuid
from typing import Any, Callable

from .bus import BUS

log = logging.getLogger("atlas.outbox")

MAX_PENDING = 8
EXPIRE_AFTER = 6 * 3600          # a draft nobody acted on stops being offered after this long

_lock = threading.Lock()
_drafts: dict[str, dict] = {}

# kind -> how to actually send it, filled in by register_sender at startup so this module does not
# have to know anything about Gmail, iCloud, Outlook or WhatsApp.
_senders: dict[str, Callable[..., str]] = {}


def register_sender(kind: str, fn: Callable[..., str]) -> None:
    _senders[kind] = fn


def stage(kind: str, to: str, body: str, subject: str = "", account: str = "", cc: str = "") -> dict:
    """Put a draft on screen and wait. Returns the draft, including the id to refer to it by."""
    _expire()
    draft = {
        "id": uuid.uuid4().hex[:8], "kind": kind, "to": to, "subject": subject,
        "body": body, "account": account, "cc": cc,
        "at": time.time(), "status": "waiting",
    }
    with _lock:
        if len(_drafts) >= MAX_PENDING:
            oldest = min(_drafts.values(), key=lambda d: d["at"])
            _drafts.pop(oldest["id"], None)
        _drafts[draft["id"]] = draft
    _emit(draft)
    log.info("staged %s to %r for approval (%s)", kind, to, draft["id"])
    return draft


def _emit(draft: dict) -> None:
    """Draw it as a card with the text editable in place."""
    where = "WhatsApp" if draft["kind"] == "whatsapp" else "Email"
    BUS.emit({
        "type": "card", "id": f"outbox_{draft['id']}", "kind": "draft",
        "kicker": f"{where} · needs your approval", "icon": "mail" if where == "Email" else "whatsapp",
        "title": f"To {draft['to']}" + (f" · {draft['subject']}" if draft["subject"] else ""),
        "draft": {"id": draft["id"], "kind": draft["kind"], "to": draft["to"],
                  "subject": draft["subject"], "body": draft["body"],
                  "account": draft["account"], "cc": draft["cc"]},
    })


def pending() -> list[dict]:
    _expire()
    with _lock:
        return [dict(d) for d in sorted(_drafts.values(), key=lambda d: d["at"])]


def get(draft_id: str) -> dict | None:
    with _lock:
        d = _drafts.get(draft_id)
        return dict(d) if d else None


def update(draft_id: str, **fields) -> bool:
    """Keep an edit made on screen, without sending it."""
    with _lock:
        d = _drafts.get(draft_id)
        if not d or d["status"] != "waiting":
            return False
        for key in ("to", "subject", "body", "cc", "account"):
            if key in fields and fields[key] is not None:
                d[key] = str(fields[key])
        return True


def discard(draft_id: str) -> bool:
    with _lock:
        d = _drafts.pop(draft_id, None)
    if d:
        BUS.emit({"type": "card", "id": f"outbox_{draft_id}", "remove": True})
        log.info("discarded draft %s", draft_id)
    return bool(d)


def send(draft_id: str, **edits) -> tuple[bool, str]:
    """Dispatch exactly what is on screen. `edits` is whatever the box held at the moment of the click."""
    with _lock:
        d = _drafts.get(draft_id)
        if not d:
            return False, "that draft is no longer waiting"
        if d["status"] != "waiting":
            return False, f"already {d['status']}"
        for key in ("to", "subject", "body", "cc", "account"):
            if edits.get(key) is not None:
                d[key] = str(edits[key])
        d["status"] = "sending"
        payload = dict(d)

    fn = _senders.get(payload["kind"])
    if not fn:
        with _lock:
            if draft_id in _drafts:
                _drafts[draft_id]["status"] = "waiting"
        return False, f"nothing is registered to send {payload['kind']}"
    try:
        result = fn(payload)
    except Exception as e:
        log.exception("sending draft %s failed", draft_id)
        with _lock:
            if draft_id in _drafts:
                _drafts[draft_id]["status"] = "waiting"
        return False, f"could not send it: {e}"

    with _lock:
        _drafts.pop(draft_id, None)
    BUS.emit({"type": "card", "id": f"outbox_{draft_id}", "remove": True})
    BUS.emit({"type": "toast", "text": "SENT"})
    log.info("sent draft %s (%s to %s)", draft_id, payload["kind"], payload["to"])
    return True, str(result or "sent")


def _expire() -> None:
    cutoff = time.time() - EXPIRE_AFTER
    with _lock:
        stale = [i for i, d in _drafts.items() if d["at"] < cutoff and d["status"] == "waiting"]
        for i in stale:
            del _drafts[i]
    for i in stale:
        BUS.emit({"type": "card", "id": f"outbox_{i}", "remove": True})
        log.info("draft %s expired unsent", i)
