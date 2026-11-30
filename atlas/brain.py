"""Runs Claude Code headless as Atlas's brain.

Uses the `claude` CLI in stream-json mode so it bills against the user's Claude
subscription (whatever `claude` is logged into), never an API key.  One long-lived
process holds the conversation; each user utterance is one turn.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import shutil
import time
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Awaitable

from . import router
from .bus import BUS
from .config import ROOT, CONFIG, DATA

log = logging.getLogger("atlas.brain")

SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
SPEECH_GROUP_CHARS = 140   # after the first sentence, group text into chunks of about this size for smoother prosody
ACKS = ["On it, sir.", "Right away.", "One moment, sir.", "Certainly. Give me a second.", "Working on it."]

# Words carrying no subject matter, so two sentences sharing only these share nothing (see _is_repeat).
FILLER = frozenset("""a an the and or but so then that this it its is are was were be been am i you your yours my me
mine we us our he she they them his her their of to in on at for with from by as if not no sir now just got have has
had do does did will would can could shall should may might one ok okay all any into over under about up down out off
again more most very there here what when which who""".split())


def _is_repeat(a: str, b: str) -> bool:
    """Whether two already-normalised sentences say the same thing.

    Two tests, because a restatement is rarely word-for-word. Character similarity catches the
    verbatim echo; shared subject matter catches the reword — "two alarms today, half nine and ten"
    against "two alarms are on today, 9:30 and 10" barely matches as characters but reuses every
    word that means anything. Both thresholds sit well clear of ordinary consecutive sentences,
    which share almost no content words at all; erring towards saying it twice is the safe side.
    """
    if SequenceMatcher(None, a, b).ratio() > 0.8:
        return True
    wa = {w for w in a.split() if w not in FILLER}
    wb = {w for w in b.split() if w not in FILLER}
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.5

# Tool failures that are not defects in Atlas's code, so they never wake the mechanic: transient or
# environmental problems, Claude Code's own tool-call complaints (a stale old_string, a wrong path)
# which the model simply retries in the same turn, and the user saying no to a tool - a decision, not
# a fault, and one the mechanic would otherwise "fix" by rewriting working code.
NOT_A_DEFECT = ("timed out", "unreachable", "not signed in", "not configured", "no window matching",
                "did not appear", "string to replace not found", "matches of the string to replace",
                "file does not exist", "file has not been read yet", "no changes to make",
                "doesn't want to proceed", "tool use was rejected", "interrupted by user",
                "could not be parsed as json",
                # Claude's allowance running out, caught inside a tool result. It is not Atlas's fault
                # and no code change cures it, but it was being filed as a defect and then spent the
                # mechanic's attempts on it.
                "hit your session limit", "hit your weekly limit", "usage limit reached",
                # Claude Code's own built-in tools (Monitor, ...) validating their own arguments. Atlas's
                # tools report validation failures as "validation error for xArguments" instead.
                "inputvalidationerror",
                # A dropped connection to the network, which retrying fixes.
                "econnreset", "socket connection was closed",
                # A slow or bot-walled site, in WebFetch's wording rather than "timed out".
                "timeout of")

# The same goes for Claude Code's own file and shell tools whatever they say: they run commands and
# edits the model composes on the spot and retries when they miss, so a non-zero exit means the model
# guessed wrong, not that Atlas is broken. Atlas's own tools still report; those failures are ours.
SELF_DRIVEN_TOOLS = ("run_command", "read_file", "edit_file", "write_file", "find_files", "search_files")

TOOL_LABELS = {
    "Bash": "run_command", "PowerShell": "run_command", "Read": "read_file", "Edit": "edit_file",
    "Write": "write_file", "Glob": "find_files", "Grep": "search_files", "WebSearch": "web_search",
    "WebFetch": "fetch_page",
}


def _claude_command() -> list[str]:
    """Resolve the claude CLI into something CreateProcess can spawn directly."""
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("`claude` CLI not found on PATH. Install: npm install -g @anthropic-ai/claude-code")
    p = Path(exe)
    if os.name != "nt":
        return [str(p)]                      # macOS/Linux: the shim on PATH is directly executable
    if p.suffix.lower() in (".cmd", ".bat", ""):
        pkg = p.parent / "node_modules" / "@anthropic-ai" / "claude-code"
        native = pkg / "bin" / "claude.exe"
        if native.exists():
            return [str(native)]
        cli = pkg / "cli.js"
        if cli.exists():
            return [shutil.which("node") or "node", str(cli)]
        return ["cmd", "/c", exe]
    return [exe]


# A tool name -> what to put on screen while it runs. "Checking." told you nothing; the point of
# the headline is to answer "what is it doing right now" without reading the Event Inspector.
DOING = {
    "gmail": "Reading your Gmail", "icloud_mail": "Reading your iCloud mail", "outlook": "Reading your work mail",
    "mail": "Going through your mail", "calendar": "Checking your calendar", "reminder": "Setting a reminder",
    "alarm": "Setting an alarm", "timer": "Setting a timer", "weather": "Checking the weather",
    "whatsapp": "On WhatsApp", "wait_for_screen": "Waiting for your next step", "quiz": "Quizzing you",
    "screen": "Looking at your screen", "watch_screen": "Watching your screen",
    "window": "Moving things around", "open_app": "Opening that", "click": "Clicking through",
    "type_text": "Typing that in", "press": "Working the keyboard", "scroll": "Scrolling",
    "web": "Searching the web", "search": "Searching", "fetch": "Reading that page",
    "read": "Reading a file", "write": "Writing a file", "edit": "Editing a file",
    "bash": "Running that", "run_command": "Running that", "glob": "Looking through files",
    "grep": "Searching your files", "remember": "Committing that to memory", "recall": "Checking what I know",
    "person": "Checking who that is", "people": "Checking who that is", "habit": "Updating your habits",
    "study": "Updating your study log", "place": "Checking where you are", "location": "Checking where you are",
    "network": "Checking your people", "follow_up": "Checking your follow-ups", "keep_in_touch": "Checking your people",
    "notify": "Pushing that to your phone", "speak": "", "headline": "", "card": "", "list": "",
}


def doing_label(tool: str) -> str:
    """A short "what I am doing" line for a tool, or "" for the ones that only draw the screen."""
    t = (tool or "").lower()
    for key, text in DOING.items():
        if key in t:
            return text
    return ""


# First impression, before any tool has run: guessed from the request itself so the screen says
# something true immediately rather than a generic word.
ASKING = [
    (("email", "inbox", "mail", "unread"), "Going through your mail"),
    (("calendar", "diary", "schedule", "meeting", "what's on", "whats on"), "Checking your calendar"),
    (("weather", "rain", "umbrella", "forecast", "cold", "hot"), "Checking the weather"),
    (("remind", "reminder"), "Setting that reminder"),
    (("alarm", "wake me"), "Setting that alarm"),
    (("timer", "countdown"), "Setting that timer"),
    (("whatsapp", "message", "text "), "On WhatsApp"),
    (("open ", "launch ", "start "), "Opening that"),
    (("screen", "see this", "look at"), "Looking at your screen"),
    (("search", "google", "look up", "find out"), "Searching"),
    (("study", "revision", "pomodoro"), "Your study session"),
    (("habit",), "Your habits"),
    (("who", "call", "catch up", "in touch"), "Checking your people"),
    (("where am i", "location", "home"), "Checking where you are"),
    (("code", "bug", "fix", "repo", "file"), "Digging through the code"),
]


# How Claude Code words a spent allowance. Matched on the phrasing rather than a status code
# because it arrives as the turn's result text, not as a structured error.
OUT_OF_ALLOWANCE = re.compile(
    r"(hit your (session|weekly|usage) limit"
    r"|usage limit reached"
    r"|out of (credits?|usage)"
    r"|\brate.?limit(ed)?\b"
    r"|quota (exceeded|exhausted)"
    r"|resets? (at |in )?\d)", re.I)
RESET_AT = re.compile(r"resets?\s+(?:at\s+)?([0-9][0-9:.]*\s*(?:am|pm)?(?:\s*\([^)]+\))?)", re.I)


def is_out_of_allowance(err: str) -> bool:
    """Whether a failed turn failed because there is no allowance left, rather than a fault."""
    return bool(OUT_OF_ALLOWANCE.search(err or ""))


def _resets_at(err: str) -> str:
    """" until 9pm", when the error says so. Spoken, so the bracketed timezone is dropped."""
    m = RESET_AT.search(err or "")
    if not m:
        return ""
    return " until " + m.group(1).split("(")[0].strip()


def gemini_available() -> bool:
    """Whether there is a second brain to hand a turn to at all."""
    try:
        from . import gemini
        return gemini.GEMINI.available
    except Exception:
        log.debug("could not check for Gemini", exc_info=True)
        return False


def _read_text(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""


def asking_label(text: str) -> str:
    low = (text or "").lower()
    for keys, label in ASKING:
        if any(k in low for k in keys):
            return label
    return "Thinking about that"


def tool_label(name: str) -> str:
    if name.startswith("mcp__"):
        return name.split("__")[-1]
    return TOOL_LABELS.get(name, name.lower())


def _subagents() -> dict:
    """Cheaper hands for the brain's own delegation (the Agent tool). The brain stays the lead on whatever
    model the router picked; well-scoped pieces go to Sonnet and bulk reading or sorting to Haiku."""
    return {
        "scoped-worker": {
            "description": "A well-scoped sub-task with a clear finish line: one specific fix, updating one package or file, "
                           "running the tests and reporting what failed, checking one page or document for one thing.",
            "prompt": "You do one well-defined piece of a larger job for the lead agent. Do exactly that piece, verify it, "
                      "and report briefly what you did and what you found. Do not widen the scope.",
            "model": router.model_id("sonnet"),
        },
        "bulk-reader": {
            "description": "High-volume, low-complexity work: summarising many emails or files, classifying or sorting a "
                           "list, pulling one field out of each of many items.",
            "prompt": "You process a batch of simple items for the lead agent: summarise, classify, sort or extract as asked. "
                      "Be fast and literal. Return the results compactly, one per item.",
            "model": router.model_id("haiku"),
        },
    }


class Brain:
    def __init__(self, speak: Callable[[str], Awaitable[None]] | None = None) -> None:
        self.speak = speak                     # async fn(sentence) -> None
        self.proc: asyncio.subprocess.Process | None = None
        self.session_id: str | None = None
        self.session_started: datetime | None = None
        self._turn_done: asyncio.Event | None = None
        self._lock = asyncio.Lock()
        self._reader_task: asyncio.Task | None = None
        self._buffer = ""            # streamed text not yet spoken
        self._final_text = ""
        self._said: list[str] = []   # sentences already spoken aloud this turn
        self._spoke_first = False
        self._speaking_enabled = True
        self._result: dict | None = None
        self.busy = False
        self.history_path = DATA / "conversation.log"
        self._interrupt_requested = False
        self._turns = 0                                  # turns in the current session (context grows with these)
        self._context_tokens = 0                         # how much the last model call had to read back
        self._last_turn_at = 0.0
        self._acked = False                              # spoke a canned acknowledgement this turn
        self._ack_idx = 0
        self._last_event_at = 0.0                        # watchdog: last time Claude Code sent us anything
        self.current_model: str | None = None            # alias last requested via set_model
        self._announced_fallback = False                 # Gemini takeover is explained once per run, not every turn
        self.mode = CONFIG.get("brain", {}).get("routing", "auto")   # auto | haiku | sonnet | opus | fable
        self.effort: str | None = None                   # raised when he says an answer was not good enough

    def _log_bug_async(self, kind: str, tool: str, detail: str, summary: str) -> None:
        try:
            from . import selfheal
            ctx = f"tool input: {summary}\nrecent errors this turn: {'; '.join(self._errors[-3:])}"
            asyncio.get_running_loop().run_in_executor(None, selfheal.log_bug, kind, tool, detail, self._current_request, ctx)
        except Exception:
            log.debug("bug logging failed", exc_info=True)

    async def _run_on_gemini(self, text: str) -> str:
        """One turn on Gemini, with Atlas's persona and Atlas's tools."""
        from . import gemini
        BUS.emit({"type": "state", "state": "thinking"})
        system = _read_text(self._runtime_prompt())
        try:
            said = await gemini.GEMINI.ask(text, system=system,
                                           on_text=self.speak if self._speaking_enabled else None)
        except Exception:
            log.exception("the Gemini turn failed")
            return "Gemini couldn't manage that, sir. Say 'use sonnet' and I'll go back to Claude."
        if said:
            self._said.append(said)
            return said
        return "Gemini had nothing to say to that, sir."

    async def _ask_gemini_instead(self, text: str, err: str) -> str:
        """Finish this turn on Gemini, because Claude's allowance has run out.

        Deliberately mid-turn rather than a mode he has to notice and switch: the allowance runs
        out in the middle of something, and "I can't, come back at 9pm" is the least useful thing
        Atlas could say at that moment. Gemini has the same tools, so the work still happens.
        """
        from . import gemini
        cfg = CONFIG.get("gemini", {}) or {}
        if not (cfg.get("fallback_when_limited", True) and gemini.GEMINI.available):
            when = _resets_at(err)
            return f"That's Claude's allowance spent, sir{when}." if when else \
                "That's Claude's allowance spent for now, sir."

        log.info("Claude is out of allowance; finishing this turn on Gemini")
        BUS.emit({"type": "model", "model": gemini.GEMINI.model, "mode": "fallback",
                  "reason": "Claude's allowance is spent"})
        BUS.emit({"type": "toast", "text": "CLAUDE LIMIT REACHED · CONTINUING ON GEMINI"})
        preface = ""
        if cfg.get("announce_fallback", True) and not self._announced_fallback:
            self._announced_fallback = True
            preface = f"Claude's allowance is spent{_resets_at(err)}, sir. I'll carry on with Gemini."
            if self._speaking_enabled and self.speak:
                await self.speak(preface)

        try:
            system = _read_text(self._runtime_prompt())
        except Exception:
            system = ""
        try:
            said = await gemini.GEMINI.ask(text, system=system,
                                           on_text=self.speak if self._speaking_enabled else None)
        except Exception:
            log.exception("the Gemini fallback failed too")
            said = ""
        if said:
            self._said.append(said)           # already spoken by on_text; don't say it twice
            return said
        return preface or "Claude's allowance is spent, sir, and Gemini couldn't pick it up either."

    def _runtime_prompt(self):
        """Persona + everything Atlas has learned, rebuilt each start so new lessons take effect."""
        try:
            from . import selfheal
            return selfheal.build_runtime_prompt()
        except Exception:
            log.exception("could not build runtime prompt; using persona only")
            local = ROOT / "persona.local.md"
            return local if local.exists() else ROOT / "PERSONA.md"

    async def _select_model(self, text: str, source: str = "voice") -> str:
        """Route the request; switch the running session's model if needed. Returns the (possibly trimmed) prompt."""
        # Only the user may change the model. A scheduler prompt (a brief, or a note to himself after a restart)
        # can easily contain the words "use opus", and must not silently repin the model because of it.
        choice = router.choose(text, self.mode, allow_override=source != "scheduler")
        # Each model keeps its own prompt cache, so dropping to a cheaper one mid-conversation re-reads the
        # whole conversation uncached: for a "thanks" after an Opus answer that costs more than it saves. A
        # light turn stays on the model already warm; once the cache has gone cold (a few minutes' pause)
        # the cheaper model is the better deal again. Moving UP is never held back.
        rank = {t: i for i, t in enumerate(router.TIERS)}
        warm = time.time() - getattr(self, "_last_reply_at", 0) < router.CACHE_WARM_SECONDS
        if (choice.reason == "auto" and not choice.effort and warm and self.current_model in rank
                and choice.model in rank and rank[choice.model] < rank[self.current_model]):
            choice.model, choice.reason = self.current_model, f"auto, staying on {self.current_model} while its cache is warm"
        if choice.new_mode and choice.new_mode != self.mode:
            self.mode = choice.new_mode
            log.info("routing mode -> %s", self.mode)
        if choice.strip:
            text = "Acknowledge the model change in a few words."
        # Gemini is a different program, not a model this session can be switched to, so the turn
        # leaves the Claude process entirely. Flagged here and acted on in ask().
        self._route_to_gemini = choice.model == router.GEMINI
        if self._route_to_gemini:
            if not gemini_available():
                self.mode = "auto" if self.mode == router.GEMINI else self.mode
                self._route_to_gemini = False
                log.info("asked for Gemini, but there's no key set; staying on Claude")
            else:
                BUS.emit({"type": "model", "model": choice.model, "mode": self.mode, "reason": choice.reason})
                return text
        # "Not good enough": the same model thinks harder first. Effort is a launch flag, so the process is
        # restarted on the same conversation with it; it drops back to the default with the next fresh session.
        if choice.effort and choice.effort != self.effort:
            self.effort = choice.effort
            log.info("effort -> %s (he asked for a better answer)", self.effort)
            await self.stop()
            await self.start(resume=self.session_id)
        if choice.model != self.current_model and self.proc and self.proc.returncode is None:
            req = {"type": "control_request", "request_id": f"model-{int(time.time()*1000)}",
                   "request": {"subtype": "set_model", "model": router.model_id(choice.model)}}
            self.proc.stdin.write((json.dumps(req) + "\n").encode())
            await self.proc.stdin.drain()
            self.current_model = choice.model
            log.info("model -> %s = %s (%s)", choice.model, router.model_id(choice.model), choice.reason)
        BUS.emit({"type": "model", "model": choice.model, "mode": self.mode, "reason": choice.reason})
        return text

    # ------------------------------------------------------------------ process
    async def start(self, resume: str | None = None) -> None:
        cmd = _claude_command() + [
            "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-mode", "bypassPermissions",
            "--mcp-config", str(ROOT / "mcp.json"),
            "--strict-mcp-config",
            "--append-system-prompt-file", str(self._runtime_prompt()),
            "--settings", str(ROOT / "atlas_settings.json"),   # deny rules: Atlas must not edit its own code
        ]
        model = CONFIG.get("brain", {}).get("claude_model")
        if model:
            cmd += ["--model", router.model_id(model)]
        if self.effort:
            cmd += ["--effort", self.effort]
        # Only the built-in tools Atlas actually uses (counted over a month of sessions). The other
        # eighteen cost ~21k tokens on every model call, about a third of the fixed context.
        builtin = CONFIG.get("brain", {}).get("builtin_tools")
        if builtin:
            cmd += ["--tools", ",".join(builtin)]
        cmd += ["--agents", json.dumps(_subagents())]
        resume = resume or self._saved_session()
        if resume:
            cmd += ["--resume", resume]
        env = dict(os.environ)
        env.pop("ANTHROPIC_API_KEY", None)   # subscription only, never API billing
        env["ATLAS_PORT"] = str(CONFIG["server"]["port"])
        log.info("starting brain: %s", " ".join(cmd))
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(ROOT), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,   # tool results with screenshots are single JSON lines far above the 64 KB default
        )
        self.session_started = datetime.now()
        self._turns = 0
        self._context_tokens = 0
        self.current_model = model    # a fresh process starts on the CLI default (or --model); router re-applies its choice
        self._reader_task = asyncio.create_task(self._read_stdout())
        asyncio.create_task(self._read_stderr())

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 5)
            except Exception:
                self.proc.kill()

    async def _ensure_running(self) -> None:
        if self.proc is None or self.proc.returncode is not None:
            await self.start(resume=self.session_id)
            return
        if getattr(self, "_tools_missing", False):
            self._tools_missing = False
            await self.stop()
            await self.start(resume=self.session_id)      # same conversation, tool server loaded afresh
            return
        reason = self._stale_session_reason()
        if reason:
            log.info("starting a fresh session (%s)", reason)
            await self.stop()
            self._forget_session()
            await self.start()

    def _stale_session_reason(self) -> str | None:
        """Every turn re-sends the whole conversation, so a session that has run all day answers more
        slowly than a fresh one. Durable facts live in lessons/memory, not in the transcript, so
        retiring a long or long-idle session costs little and keeps replies quick."""
        cfg = CONFIG.get("brain", {})
        if cfg.get("new_session_daily") and self.session_started and self.session_started.date() != datetime.now().date():
            return "new day"
        max_turns = int(cfg.get("max_session_turns", 0) or 0)
        if max_turns and self._turns >= max_turns:
            return f"{self._turns} turns"
        # Turns are a poor measure on their own: one screen-driving proactive check can add more
        # than forty quick questions, and a 150k-token session made every reply slow and vaguer.
        max_ctx = int(cfg.get("max_context_tokens", 0) or 0)
        if max_ctx and self._context_tokens >= max_ctx:
            return f"{self._context_tokens // 1000}k tokens of context"
        idle_h = float(cfg.get("session_idle_hours", 0) or 0)
        if idle_h and self._last_turn_at and (time.time() - self._last_turn_at) > idle_h * 3600:
            return f"idle {idle_h:g}h"
        return None

    # ------------------------------------------------------------------ turns
    async def ask(self, text: str, source: str = "voice", speak: bool = True, images: list[dict] | None = None, speaker: str | None = None, device: str | None = None) -> str:
        """Send one user turn and wait for the final answer. Streams sentences to TTS."""
        async with self._lock:
            await self._ensure_running()
            self._turns += 1
            self._last_turn_at = time.time()
            self.busy = True
            self._speaking_enabled = speak
            self._buffer, self._final_text, self._result = "", "", None
            self._said = []
            self._spoke_first = False
            self._acked = False
            self._interrupt_requested = False
            self._current_request = text
            self._errors: list[str] = []          # tool errors seen this turn, for the bug log
            self._tool_calls: dict[str, tuple] = {}
            self._turn_done = asyncio.Event()
            BUS.emit({"type": "tools_clear"})
            BUS.emit({"type": "state", "state": "thinking"})
            self._route_to_gemini = False
            try:
                text = await self._select_model(text, source)
            except Exception:
                log.exception("model routing failed; continuing with current model")
            if self._route_to_gemini:
                # He asked for Gemini outright. Same tools, same voice, different engine.
                self._final_text = await self._run_on_gemini(text)
                self.busy = False
                self._log("atlas", self._final_text)
                BUS.emit({"type": "assistant_done", "text": self._final_text})
                BUS.emit({"type": "state", "state": "idle"})
                return self._final_text
            from .config import now_here, local_timezone
            stamp = now_here().strftime("%A %d %B %Y, %H:%M") + f" {local_timezone().split('/')[-1].replace('_', ' ')} time"
            hint = "" if source == "scheduler" else " · if tools are needed, first write one short sentence saying what you're doing (it is spoken while you work), then act · put details on screen with show_card/show_list, speak the short version"
            who = f" · spoken by {speaker}" if speaker else ""
            content: list[dict] = [{"type": "text", "text": f"[{stamp} · via {device or source}{who}{hint}] {text}"}]
            for im in images or []:
                content.append({"type": "image", "source": {"type": "base64", "media_type": im.get("mime", "image/png"), "data": im["b64"]}})
            msg = {"type": "user", "message": {"role": "user", "content": content}}
            self._log("user", text)
            try:
                self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                await self.proc.stdin.drain()
                await self._wait_for_turn()
            except asyncio.TimeoutError:
                await self.hard_interrupt("stuck", grace=2.0)
                self._final_text = self._final_text or "That took too long, sir. I've stopped it."
            except (BrokenPipeError, ConnectionResetError):
                self._final_text = "My connection to Claude dropped. Give me a second and try again."
                self.proc = None
            finally:
                await self._flush_speech(final=True)
                self.busy = False
                self._last_reply_at = time.time()      # the current model's cache is warm from here
            res = self._result or {}
            if res.get("is_error") and self._interrupt_requested and not res.get("killed"):
                res = {"killed": True, "result": "interrupted"}     # a polite interrupt reports as an error; it isn't one
            if res.get("killed"):
                # user pressed stop, barged in with a new request, or the watchdog fired: not an error
                why = res.get("result", "")
                self._final_text = {"interrupted": "Stopped, sir.", "barge-in": ""}.get(why, "That got stuck, sir. I've stopped it; ask again if you'd like.")
                BUS.emit({"type": "tool", "id": f"__interrupted__{int(time.time())}", "name": "interrupted", "status": "error", "summary": why})
                if self._final_text and self._speaking_enabled and self.speak:
                    await self.speak(self._final_text)
            elif res.get("is_error"):
                err = res.get("result") or "unknown error"
                log.error("brain error: %s", err)
                if "authenticate" in err.lower() or "oauth" in err.lower():
                    notice = "Claude Code is signed out on the laptop, sir: run claude there and sign in."
                    await self.stop()          # next turn spawns a fresh process that picks up the new login
                    self.proc = None
                    from . import gemini
                    BUS.emit({"type": "toast", "text": "CLAUDE SIGNED OUT · ANSWERING ON GEMINI"})
                    if self._speaking_enabled and self.speak:
                        await self.speak(notice)
                        self._said.append(notice)
                    # signed out is not a reason to go silent: Gemini has the same tools
                    said = await self._run_on_gemini(text) if gemini.GEMINI.available else ""
                    self._final_text = f"{notice}\n\n{said}" if said else notice
                elif is_out_of_allowance(err):
                    # The allowance, not a fault. Rather than telling him to come back in four
                    # hours, hand this turn to Gemini, which has the same tools and can finish it.
                    self._final_text = await self._ask_gemini_instead(text, err)
                elif not self._final_text:
                    self._final_text = f"Something went wrong: {err[:200]}"
                if self._speaking_enabled and self.speak and not self._said:
                    await self.speak(self._final_text)
            self._log("atlas", self._final_text)
            BUS.emit({"type": "assistant_done", "text": self._final_text})
            return self._final_text

    async def interrupt(self) -> None:
        """Polite interrupt: asks Claude Code to stop the current turn."""
        if not self.proc or self.proc.returncode is not None:
            return
        req = {"type": "control_request", "request_id": f"int-{int(time.time()*1000)}", "request": {"subtype": "interrupt"}}
        self._interrupt_requested = True
        try:
            self.proc.stdin.write((json.dumps(req) + "\n").encode())
            await self.proc.stdin.drain()
        except Exception:
            log.exception("interrupt failed")

    async def hard_interrupt(self, reason: str = "interrupted", grace: float = 3.0) -> None:
        """Interrupt, and if Claude Code doesn't stop within `grace` seconds (a stuck tool call), kill the
        process tree. The next request resumes the same conversation in a fresh process."""
        if not self.busy:
            return
        await self.interrupt()
        if self._turn_done:
            try:
                await asyncio.wait_for(self._turn_done.wait(), grace)
                return
            except asyncio.TimeoutError:
                pass
        log.warning("brain did not stop within %.0fs; killing process tree (%s)", grace, reason)
        await self.kill()
        self._result = {"is_error": True, "result": reason, "killed": True}
        if self._turn_done:
            self._turn_done.set()

    async def kill(self) -> None:
        proc, self.proc = self.proc, None
        if not proc or proc.returncode is not None:
            return
        try:
            # /T takes the MCP tool server and anything it launched down with it
            if os.name != "nt":
                proc.kill()                  # no taskkill outside Windows; the process group goes with it
                return
            k = await asyncio.create_subprocess_exec("taskkill", "/F", "/T", "/PID", str(proc.pid),
                                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(k.wait(), 10)
        except Exception:
            log.debug("taskkill failed, falling back to kill()", exc_info=True)
            try:
                proc.kill()
            except Exception:
                pass

    async def _wait_for_turn(self) -> None:
        """Wait for the turn to finish. Raises TimeoutError if nothing at all has happened (no tokens,
        no tool events) for `tool_watchdog_seconds` -- a stuck tool call -- or if the whole turn runs
        past `max_turn_seconds`.

        The two are kept apart deliberately. A turn that is still producing output has not stalled, so
        hitting the ceiling is not a defect and must not be filed as one: reporting it as "stalled for
        0s" both lies in the log and buries the real stalls under false ones.
        """
        watchdog = float(CONFIG.get("brain", {}).get("tool_watchdog_seconds", 120))
        ceiling = float(CONFIG.get("brain", {}).get("max_turn_seconds", 1800))
        started = time.time()
        self._last_event_at = started
        polled = started
        while True:
            try:
                await asyncio.wait_for(self._turn_done.wait(), 5)
                return
            except asyncio.TimeoutError:
                now = time.time()
                gap = now - polled
                polled = now
                if gap > 60:
                    # we poll every 5s, so a gap this long means the laptop slept: that time is not a stall
                    self._last_event_at += gap
                    started += gap
                idle = now - self._last_event_at
                if idle > watchdog:
                    log.warning("turn watchdog fired after %.0fs idle", idle)
                    stuck = next((n for n, _ in reversed(list(self._tool_calls.values()))), "unknown")
                    self._log_bug_async("watchdog_stall", stuck,
                                        f"a tool call stalled with no output for {idle:.0f}s and was killed", "")
                    raise
                if now - started > ceiling:
                    log.warning("turn hit the %.0fs ceiling after %.0fs, still active %.0fs ago",
                                ceiling, now - started, idle)
                    raise

    # ------------------------------------------------------------------ output parsing
    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        proc = self.proc
        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError as e:
                # a line above the stream limit: skip it rather than killing the reader (which froze whole turns)
                log.error("oversized line from claude (%s); skipping", e)
                continue
            except Exception:
                log.exception("reading from claude failed")
                break
            if not line:
                break
            try:
                ev = json.loads(line.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                log.debug("non-json from claude: %s", line[:200])
                continue
            try:
                await self._handle(ev)
            except Exception:
                log.exception("handling event failed")
        log.warning("brain process exited (%s)", proc.returncode)
        if proc.returncode not in (0, None) and self.session_id:
            # a resume of a stale/corrupt session is the usual cause; start clean next time
            self._forget_session()
        if self._turn_done and not self._turn_done.is_set():
            self._result = {"is_error": True, "result": "Claude Code process exited"}
            self._turn_done.set()

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        proc = self.proc
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            log.debug("claude stderr: %s", line.decode("utf-8", "replace").rstrip())

    async def _handle(self, ev: dict) -> None:
        t = ev.get("type")
        self._last_event_at = time.time()
        if t == "system" and ev.get("subtype") == "init":
            self.session_id = ev.get("session_id") or self.session_id
            self._save_session()
            log.info("session %s model=%s tools=%d", self.session_id, ev.get("model"), len(ev.get("tools", [])))
            # A brain started while Windows was dropping into standby came back with only Claude's
            # own 27 tools: its tool server never connected, so it could not open Chrome or read mail
            # for hours. Note it, and the next turn starts the process again.
            if not any(str(n).startswith("mcp__atlas__") for n in ev.get("tools", [])):
                servers = {s.get("name"): s.get("status") for s in ev.get("mcp_servers", []) if isinstance(s, dict)}
                log.warning("brain started without its tool server (%s); restarting it before the next turn", servers or "no status")
                self._tools_missing = True
        elif t == "control_response":
            # A refused set_model left every request on the previous model for weeks without a trace.
            r = ev.get("response") or {}
            if r.get("subtype") == "error":
                log.warning("Claude Code refused %s: %s", r.get("request_id"), str(r.get("error"))[:200])
                if str(r.get("request_id", "")).startswith("model-"):
                    self.current_model = None          # so the next turn asks again
        elif t == "stream_event":
            e = ev.get("event", {})
            if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                txt = e["delta"]["text"]
                self._final_text += txt
                self._buffer += txt
                BUS.emit({"type": "assistant_delta", "text": txt})
                await self._flush_speech()
            elif e.get("type") == "content_block_stop":
                if self._buffer.strip():
                    # end of a text block (usually right before a tool call): speak what's buffered now,
                    # so "Opening Chrome now." is heard while Chrome opens rather than after
                    await self._flush_speech(final=True)
                    self._spoke_first = True
                # Keep the text readable across blocks ("now. Done", not "now.Done"). This used to sit
                # under the buffer check above, which a fully spoken sentence had already emptied.
                if self._final_text and not self._final_text.endswith((" ", "\n")):
                    self._final_text += " "
                    BUS.emit({"type": "assistant_delta", "text": " "})
        elif t == "assistant":
            u = ev.get("message", {}).get("usage") or {}
            if u:
                self._context_tokens = sum(int(u.get(k) or 0) for k in
                                           ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            content = ev.get("message", {}).get("content", [])
            for block in content:
                if block.get("type") == "tool_use":
                    name = block.get("name", "")
                    if not self._final_text.strip() and not self._acked and self._speaking_enabled and self.speak \
                            and name not in ("ToolSearch",) and not name.endswith(("set_headline", "show_card", "show_list", "speak")):
                        # Claude went straight to work without saying anything: acknowledge out loud so the user
                        # isn't left in silence, while the tool runs in the background.
                        self._acked = True
                        await self.speak(ACKS[self._ack_idx % len(ACKS)])
                        self._ack_idx += 1
                    summary = _summarize_input(name, block.get("input", {}))
                    self._tool_calls[block.get("id")] = (tool_label(name), summary)
                    BUS.emit({"type": "tool", "id": block.get("id"), "name": tool_label(name), "status": "running", "summary": summary})
                    doing = doing_label(name)
                    if doing:
                        BUS.emit({"type": "headline", "text": doing})
                    BUS.emit({"type": "state", "state": "working"})
            if not self._final_text:
                for block in content:
                    if block.get("type") == "text":
                        self._final_text += block["text"]
                        self._buffer += block["text"]
        elif t == "user":
            for block in ev.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tid = block.get("tool_use_id")
                    is_err = block.get("is_error")
                    BUS.emit({"type": "tool", "id": tid, "status": "error" if is_err else "done"})
                    if is_err:
                        name, summ = self._tool_calls.get(tid, ("unknown", ""))
                        detail = _result_text(block.get("content"))
                        if name not in SELF_DRIVEN_TOOLS and not any(w in detail.lower() for w in NOT_A_DEFECT):
                            self._errors.append(f"{name}: {detail[:300]}")
                            self._log_bug_async("tool_error", name, detail, summ)
        elif t == "result":
            self._result = ev
            self.session_id = ev.get("session_id") or self.session_id
            if ev.get("result") and not self._final_text:
                self._final_text = ev["result"]
                self._buffer = ev["result"]
            if self._turn_done:
                self._turn_done.set()

    def _unsaid(self, text: str) -> tuple[str, list[str]]:
        """Whatever in `text` he has not already been told aloud this turn, and its fingerprints.

        The line narrated before a tool call and the answer written after it routinely carry the
        same sentence, and speaking both reads it out to him twice over. Short interjections are
        left alone: repeating "Done, sir" costs nothing, repeating a whole answer grates.

        The fingerprints are handed back rather than recorded here, because a chunk that is too
        short to speak yet goes back into the buffer — marking it said before it has been said
        would silence it for good when it comes round again.
        """
        keep: list[str] = []
        marks: list[str] = []
        for part in SENTENCE_END.split(text):
            sentence = part.strip()
            if not sentence:
                continue
            norm = re.sub(r"[^a-z0-9 ]", "", sentence.lower()).strip()
            if len(norm.split()) >= 4 and any(_is_repeat(norm, prev) for prev in self._said + marks):
                log.info("already said that; not repeating it: %r", sentence[:60])
                continue
            marks.append(norm)
            keep.append(sentence)
        return " ".join(keep), marks

    async def _say_once(self, text: str, marks: list[str]) -> None:
        self._said.extend(marks)
        await self.speak(text)

    async def _flush_speech(self, final: bool = False) -> None:
        if not (self._speaking_enabled and self.speak):
            self._buffer = ""
            return
        if final:
            chunk, marks = self._unsaid(self._buffer.strip())
            self._buffer = ""
            if chunk:
                await self._say_once(chunk, marks)
            return
        parts = SENTENCE_END.split(self._buffer)
        if len(parts) > 1:
            complete, self._buffer = [p.strip() for p in parts[:-1] if p.strip()], parts[-1]
            if not complete:
                return
            if not self._spoke_first:
                # First sentence goes out alone so speech starts as early as possible.
                first, marks = self._unsaid(complete.pop(0))
                if first:
                    await self._say_once(first, marks)
                    self._spoke_first = True
            # Later sentences are grouped so the voice keeps its flow across sentence boundaries.
            group, marks = self._unsaid(" ".join(complete))
            if group:
                if len(group) >= SPEECH_GROUP_CHARS:
                    await self._say_once(group, marks)
                else:
                    self._buffer = group + " " + self._buffer if self._buffer else group + " "

    # ------------------------------------------------------------------ session persistence (survive restarts)
    SESSION_FILE = DATA / "session.json"

    def _saved_session(self) -> str | None:
        try:
            d = json.loads(self.SESSION_FILE.read_text(encoding="utf-8"))
            if d.get("date") == datetime.now().strftime("%Y-%m-%d") or not CONFIG["brain"].get("new_session_daily"):
                return d.get("session_id")
        except Exception:
            pass
        return None

    def _save_session(self) -> None:
        try:
            self.SESSION_FILE.write_text(json.dumps({"session_id": self.session_id, "date": datetime.now().strftime("%Y-%m-%d")}), encoding="utf-8")
        except Exception:
            pass

    def _forget_session(self) -> None:
        self.session_id = None
        self.effort = None                               # a fresh conversation starts at the default effort
        try:
            self.SESSION_FILE.unlink(missing_ok=True)
        except Exception:
            pass

    def _log(self, who: str, text: str) -> None:
        try:
            with self.history_path.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} [{who}] {text}\n")
        except Exception:
            pass


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


def _summarize_input(name: str, inp: dict) -> str:
    for key in ("query", "q", "command", "description", "pattern", "file_path", "url", "text", "subject", "to", "name", "app", "title"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            v = v.strip().replace("\n", " ")
            return v[:70] + ("…" if len(v) > 70 else "")
    return ""
