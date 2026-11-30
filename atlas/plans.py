"""Catches the plans you make but forget to tell Atlas about.

"I'll wake Sam at 7" said out loud, or typed to someone on WhatsApp, never reaches Atlas unless
you repeat it. Three cheap stages fix that without sending everything you say to the model:

1. Sources. Messages you send and receive on WhatsApp, and (if enabled) speech the laptop
   microphone overhears when nobody said the wake word. Overheard audio is transcribed on this
   machine, never saved, and only lines that look like a plan (a time, a day, a promise) are kept.
2. A cheap model, run in batches, turns those lines into proposals: an alarm or a reminder.
3. Each proposal is a card with Set and Dismiss buttons. Nothing is set until you tap. Once you
   have approved enough of them with few refusals, `plans.auto_after` lets the safe ones go through
   by themselves (off by default).

Anything overheard that was not a plan is thrown away at once; kept lines are purged after
`plans.keep_hours`.
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime

from .bus import BUS
from .config import CONFIG, DATA, ROOT
from .router import model_id

log = logging.getLogger("atlas.plans")
INBOX = DATA / "plans_inbox.jsonl"      # candidate lines waiting for the model
STATE = DATA / "plans.json"             # cursor, what was already proposed, how often you said yes
CFG = CONFIG.get("plans", {}) or {}
_lock = threading.Lock()

# A line is only worth the model's time if it names a time or a day.
_TIMEISH = re.compile(
    r"\b\d{1,2}(:\d{2})?\s?(am|pm|a\.m\.?|p\.m\.?)\b|\bo'?clock\b|\b(at|by|before|around|until)\s+\d{1,2}(:\d{2})?\b|"
    r"\b(tomorrow|tonight|this (morning|evening|afternoon)|later today|next week|in (an?|\d+|half an?) (hour|minute|min)s?|"
    r"(mon|tues|wednes|thurs|fri|satur|sun)day)\b", re.I)
_WAKE = re.compile(r"\b(hey|ok|okay)?\s*(atlas|jarvis)\b", re.I)


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"cursor": 0, "seen": [], "pending": {}, "accepted": 0, "dismissed": 0}


def _save(st: dict) -> None:
    st["seen"] = st["seen"][-300:]
    STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")


def ingest(text: str, src: str, who: str = "", chat: str = "") -> bool:
    """Keep a line only if it could be a plan. Everything else is dropped here, unrecorded."""
    text = (text or "").strip()
    if len(text) < 8 or not _TIMEISH.search(text) or (src == "ambient" and _WAKE.search(text)):
        return False
    with _lock, open(INBOX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "src": src, "who": who, "chat": chat, "text": text[:400]}) + "\n")
    return True


def _take_candidates() -> list[dict]:
    """Everything waiting, oldest first; lines past keep_hours are dropped unread."""
    if not INBOX.exists():
        return []
    cutoff = time.time() - float(CFG.get("keep_hours", 24)) * 3600
    out = []
    with _lock:
        for line in INBOX.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d["ts"] >= cutoff:
                out.append(d)
    return out


def _clear(taken: list[dict]) -> None:
    done = {(d["ts"], d["text"]) for d in taken}
    with _lock:
        keep = [l for l in (INBOX.read_text(encoding="utf-8").splitlines() if INBOX.exists() else [])
                if (lambda d: (d.get("ts"), d.get("text")) not in done)(json.loads(l))]
        INBOX.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")


def scan_whatsapp() -> None:
    """Pull new incoming WhatsApp messages into the candidate pile (outgoing ones arrive via ingest)."""
    path = DATA / "whatsapp_inbox.jsonl"
    if not path.exists():
        return
    st = _state()
    cursor = st.get("cursor", 0)
    newest = cursor
    for line in path.read_text(encoding="utf-8").splitlines()[-400:]:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        ts = float(d.get("ts") or 0)
        if ts <= cursor or d.get("call"):
            continue
        newest = max(newest, ts)
        ingest(d.get("text", ""), "whatsapp", who=d.get("name", ""), chat=d.get("chat", ""))
    if newest != cursor:
        st["cursor"] = newest
        _save(st)


async def triage() -> int:
    """Turn waiting candidates into proposals. Returns how many cards went up."""
    cands = _take_candidates()
    if not cands:
        return 0
    from .brain import _claude_command
    now = datetime.now()
    lines = "\n".join(f"{i+1}. [{c['src']}{' / ' + c['who'] if c['who'] else ''}{' / chat ' + c['chat'][:20] if c['chat'] else ''}] {c['text']}"
                      for i, c in enumerate(cands[-40:]))
    prompt = (
        f"Now is {now:%A %d %B %Y, %H:%M}. The user is the person this assistant works for. Below are lines he said aloud ('ambient', "
        "'who' is the recognised speaker, blank if unknown), sent to someone on WhatsApp ('whatsapp / me' means he wrote "
        "it), or received. Find only firm plans or promises that need him to act at a particular time, such as "
        "waking someone, being somewhere, calling, collecting something. Ignore chat, hypotheticals, things only "
        "other people do, and anything with no time you can pin down. Output ONLY a JSON array, no prose, each item "
        '{"what": "short label, e.g. Wake Sam", "when": "YYYY-MM-DDTHH:MM", "mode": "alarm" for waking someone or '
        'something he must not miss, otherwise "reminder", "why": "the words that showed it"}. '
        "Resolve times like 'tomorrow at 7' against now. If there are none, output [].\n\n" + lines)
    cmd = _claude_command() + ["-p", prompt, "--no-session-persistence", "--model", model_id(CFG.get("model", "haiku")),
                               "--strict-mcp-config", "--mcp-config", str(DATA / "no_mcp.json")]
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(ROOT), env=env,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        m = re.search(r"\[.*\]", (out or b"").decode("utf-8", "replace"), re.S)
        found = json.loads(m.group(0)) if m else []
    except Exception:
        log.debug("plan triage failed", exc_info=True)
        return 0                                    # leave the candidates in place; the next pass retries
    _clear(cands)
    shown = 0
    for p in found:
        try:
            when = datetime.strptime(str(p["when"]), "%Y-%m-%dT%H:%M")
        except (KeyError, ValueError):
            continue
        if when <= now:
            continue
        shown += _propose(str(p.get("what") or "Reminder")[:80], when,
                          "alarm" if p.get("mode") == "alarm" else "say", str(p.get("why", ""))[:160])
    return shown


def _propose(what: str, when: datetime, mode: str, why: str) -> int:
    from . import reminders as rem
    key = hashlib.sha1(f"{what.lower()}|{when:%Y-%m-%dT%H:%M}".encode()).hexdigest()[:10]
    st = _state()
    if key in st["seen"]:
        return 0
    st["seen"].append(key)
    # Already covered by something he set himself: same moment, shared word.
    words = {w for w in re.findall(r"[a-z]{4,}", what.lower())}
    for r in rem.list_all():
        try:
            gap = abs((datetime.strptime(r["when"], "%Y-%m-%dT%H:%M") - when).total_seconds())
        except ValueError:
            continue
        if gap <= 600 and (words & set(re.findall(r"[a-z]{4,}", r["text"].lower())) or not words):
            _save(st)
            return 0
    pid = uuid.uuid4().hex[:8]
    st["pending"][pid] = {"what": what, "when": when.strftime("%Y-%m-%dT%H:%M"), "mode": mode}
    auto = int(CFG.get("auto_after", 0))
    if auto and st["accepted"] >= auto and st["dismissed"] * 5 <= st["accepted"]:
        _save(st)
        accept(pid)
        BUS.emit({"type": "toast", "text": f"SET: {what} {when:%a %H:%M}"})
        return 1
    _save(st)
    BUS.emit({"type": "card", "id": f"plan_{pid}", "kicker": "I noticed a plan", "icon": "clock",
              "title": what, "highlight": f"{when:%a %d %b, %H:%M}" + (" · alarm" if mode == "alarm" else " · reminder"),
              "lines": [f"You said: {why}"] if why else [], "kind": "alert",
              "actions": [{"label": "Set it", "do": "plan_accept", "arg": pid, "done": "Set", "removes": True},
                          {"label": "Dismiss", "do": "plan_dismiss", "arg": pid, "done": "Dismissed", "removes": True,
                           "style": "danger"}]})
    return 1


def accept(pid: str) -> bool:
    from . import reminders as rem
    st = _state()
    p = st["pending"].pop(pid, None)
    if not p:
        return False
    rem.add(p["what"], datetime.strptime(p["when"], "%Y-%m-%dT%H:%M"), mode=p["mode"])
    st["accepted"] += 1
    _save(st)
    BUS.emit({"type": "card", "id": f"plan_{pid}", "remove": True})
    return True


def dismiss(pid: str) -> bool:
    st = _state()
    ok = st["pending"].pop(pid, None) is not None
    st["dismissed"] += 1 if ok else 0
    _save(st)
    BUS.emit({"type": "card", "id": f"plan_{pid}", "remove": True})
    return ok


# --------------------------------------------------------------- overheard speech
class Ambient(threading.Thread):
    """Transcribes overheard speech on this machine, one clip at a time, only when the engine is idle."""

    def __init__(self, transcriber) -> None:
        super().__init__(daemon=True, name="ambient")
        self.transcriber = transcriber
        self.q: queue.Queue = queue.Queue(maxsize=2)

    def submit(self, audio) -> None:
        try:
            self.q.put_nowait(audio)
        except queue.Full:
            pass                                    # busy: dropping overheard speech is fine, interrupting you is not

    def run(self) -> None:
        from .ears import _identify_speaker
        while True:
            audio = self.q.get()
            if self.transcriber._lock.locked():     # someone is talking to Atlas: that always goes first
                continue
            try:
                # Only his own voice counts. Anything else the mic hears -- a film, a YouTube video,
                # someone on a call -- is dropped before it is even transcribed, so a character
                # saying "meet me at five tomorrow" can never become a plan. Fails closed: a clip
                # that is not confidently him is ignored, which costs a missed plan, never a false one.
                who, _ = _identify_speaker(audio)
                if not who:
                    continue
                text = self.transcriber.transcribe(audio)
                if len(text) < 8 or not _TIMEISH.search(text):
                    continue
                ingest(text, "ambient", who=who)
            except Exception:
                log.debug("ambient clip failed", exc_info=True)
