"""Self-repair and learning for Atlas.

Both run OUTSIDE the live conversational brain, so the assistant never edits the code it is
currently executing.

- Mechanic: when the brain reports a tool error or a watchdog kill, a bug is logged. A separate
  `claude -p` engineer session investigates and fixes the code in this repo. The fix is smoke
  tested; only a passing fix is committed to git and triggers a restart. A failing fix is reverted
  with `git checkout`, so a bad self-fix can never brick Atlas.

- Learning: after a conversation, a cheap `claude -p` distils durable lessons (preferences,
  corrections, better ways to do a task) into data/lessons.md, which is injected into the brain's
  system prompt every session via build_runtime_prompt().
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .config import ROOT, DATA, CONFIG
from .router import model_id

log = logging.getLogger("atlas.selfheal")

BUGS = DATA / "bugs.jsonl"
LESSONS = DATA / "lessons.md"
MAX_LESSON_BYTES = 24_000    # past this, the list is rewritten short (see consolidate_lessons)
RUNTIME_PROMPT = DATA / "runtime_prompt.md"
CFG = CONFIG.get("selfheal", {})


# ============================================================== git helpers
def _git(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, check=check)


def _has_git() -> bool:
    return (ROOT / ".git").exists()


def _dirty() -> bool:
    return bool(_git("status", "--porcelain").stdout.strip())


def _checkpoint() -> None:
    """Commit any uncommitted work before the mechanic touches the tree, so a revert can never destroy
    changes made by the user or the live assistant. Everything stays recoverable in git history."""
    if _has_git() and _dirty():
        _git("add", "-A")
        _git("-c", "user.name=Atlas Checkpoint", "-c", "user.email=atlas@localhost",
             "commit", "-q", "-m", "wip: checkpoint before self-heal")


def _revert() -> None:
    """Undo ONLY the mechanic's own changes, back to the last commit (which _checkpoint just made),
    so uncommitted work is preserved rather than thrown away."""
    _git("reset", "--hard", "HEAD")
    _git("clean", "-fd", "atlas", "ui", "scripts")


def _commit(message: str) -> str | None:
    if not _dirty():
        return None
    _git("add", "-A")
    _git("-c", "user.name=Atlas Self-Heal", "-c", "user.email=atlas@localhost", "commit", "-q", "-m", message)
    return _git("rev-parse", "--short", "HEAD").stdout.strip()


# ============================================================== bug log
def log_bug(kind: str, tool: str, detail: str, request: str = "", context: str = "") -> None:
    """Record a runtime defect for the mechanic. Deduplicated loosely by (tool, first line of detail)."""
    if not CFG.get("enabled", True):
        return
    entry = {
        "id": f"{int(time.time())}-{abs(hash((tool, detail[:80]))) % 10000:04d}",
        "at": datetime.now().isoformat(timespec="seconds"),
        "kind": kind, "tool": tool, "detail": detail[:2000], "request": request[:500], "context": context[:2000],
        "status": "open", "attempts": 0,
    }
    try:
        recent = _read_bugs()[-15:]
        sig = (tool, detail[:80])
        for b in recent:
            if (b["tool"], b["detail"][:80]) == sig and b["status"] in ("open", "fixed") and \
               (datetime.now() - datetime.fromisoformat(b["at"])).total_seconds() < 86400:
                return  # already known
        with BUGS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        log.info("logged bug %s from %s: %s", entry["id"], tool, detail[:80])
    except Exception:
        log.exception("could not log bug")


def _read_bugs() -> list[dict]:
    if not BUGS.exists():
        return []
    out = []
    for line in BUGS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def _write_bugs(bugs: list[dict]) -> None:
    BUGS.write_text("\n".join(json.dumps(b) for b in bugs) + "\n", encoding="utf-8")


def _update_bug(bug_id: str, **fields) -> None:
    bugs = _read_bugs()
    for b in bugs:
        if b["id"] == bug_id:
            b.update(fields)
    _write_bugs(bugs)


_recovered = False
_blocked_until = 0.0          # while Claude's allowance is spent there is no point starting the mechanic


def _after(attempts: int) -> str:
    """What a bug becomes when an attempt on it did not land: retried, or handed to a person."""
    return "open" if attempts < int(CFG.get("max_attempts", 2)) else "needs_human"


def _recover_stale() -> None:
    """Free bugs left `in_progress` by a process that died mid-fix.

    The mechanic marks a bug in_progress on start and resolves it on every normal exit, but a
    restart or crash in the ten minutes it runs skips all of those -- and the self-heal often
    restarts Atlas itself. Nothing ever picked such a bug up again: six were found stuck for four
    to five weeks. A freshly started process cannot have a mechanic running, so anything still
    in_progress at that point is orphaned.
    """
    global _recovered
    if _recovered:
        return
    _recovered = True
    for b in _read_bugs():
        if b.get("status") == "in_progress":
            _update_bug(b["id"], status=_after(b.get("attempts", 0)), last="interrupted by a restart")


def next_open_bug() -> dict | None:
    if time.time() < _blocked_until:
        return None
    _recover_stale()
    max_attempts = int(CFG.get("max_attempts", 2))
    for b in _read_bugs():
        if b["status"] == "open" and b.get("attempts", 0) < max_attempts:
            return b
    return None


# ============================================================== smoke test
def smoke_test() -> tuple[bool, str]:
    """Fast gate: byte-compile and import every module. Catches the syntax/import breakage that a
    bad edit most often causes, without launching the whole app."""
    py = str(ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    if not os.path.exists(py):
        py = "python"
    compile_ = subprocess.run([py, "-m", "compileall", "-q", "atlas", "scripts"], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=120)
    if compile_.returncode != 0:
        return False, "compileall failed:\n" + (compile_.stdout + compile_.stderr)[-1500:]
    mods = ("atlas.main atlas.brain atlas.server atlas.voice atlas.ears atlas.scheduler "
            "atlas.tools_server atlas.selfheal atlas.presence atlas.router "
            "atlas.integrations.desktop atlas.integrations.whatsapp atlas.integrations.outlook "
            "atlas.integrations.google atlas.integrations.icloud atlas.integrations.calendars atlas.integrations.weather")
    imp = subprocess.run([py, "-c", "import " + ", ".join(mods.split())], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    if imp.returncode != 0:
        return False, "import failed:\n" + (imp.stdout + imp.stderr)[-1500:]
    return True, "ok"


# ============================================================== the mechanic
async def run_mechanic(bug: dict) -> bool:
    """Run a separate Claude Code engineer session to fix one bug. Returns True if a verified fix landed."""
    from .brain import _claude_command, is_out_of_allowance
    global _blocked_until
    # The count AFTER this attempt. The retry-or-give-up decisions below used bug["attempts"], the
    # copy read before it was incremented, so the last attempt always looked like it had one left:
    # bugs stayed "open" forever and none ever reached needs_human.
    attempts = bug.get("attempts", 0) + 1
    _update_bug(bug["id"], attempts=attempts, status="in_progress")
    _checkpoint()   # preserve any uncommitted work in git before the mechanic starts

    prompt = _mechanic_prompt(bug)
    cmd = _claude_command() + [
        "-p", prompt,
        "--no-session-persistence",
        "--permission-mode", "bypassPermissions",
        "--model", model_id(CFG.get("mechanic_model", "sonnet")),
        "--add-dir", str(ROOT),
        "--mcp-config", str(ROOT / "mcp.json"), "--strict-mcp-config",
    ]
    # NOTE: no --settings guard here: the mechanic is *allowed* to edit the code. It is a separate
    # process from the live brain and its work is gated by the smoke test + git below.
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    log.info("mechanic investigating bug %s (%s)", bug["id"], bug["tool"])
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(ROOT), env=env,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=float(CFG.get("mechanic_timeout", 600)))
        summary = (out or b"").decode("utf-8", "replace").strip()[-800:]
    except asyncio.TimeoutError:
        log.warning("mechanic timed out on bug %s", bug["id"])
        if _has_git():
            _revert()
        _update_bug(bug["id"], status=_after(attempts), last="mechanic timed out")
        return False
    except Exception as e:
        log.exception("mechanic failed to run")
        _update_bug(bug["id"], status=_after(attempts), last=f"mechanic error: {e}")
        return False

    # Out of allowance is not a verdict on the bug. The mechanic prints the limit message as its
    # "answer", it changes nothing, and that used to be read as "nothing to fix" -- 27 of 29 open
    # bugs were closed out that way without anyone having looked at them. Hand the attempt back,
    # discard anything half-done, and stand down until the limit has had time to lift.
    if is_out_of_allowance(summary):
        if _has_git() and _dirty():
            _revert()
        _blocked_until = time.time() + 1800
        _update_bug(bug["id"], status="open", attempts=attempts - 1, last="Claude allowance spent; will retry later")
        log.info("mechanic hit Claude's allowance on bug %s; not counting the attempt, pausing 30 min", bug["id"])
        return False

    if not (_has_git() and _dirty()):
        log.info("mechanic made no code changes for bug %s", bug["id"])
        _update_bug(bug["id"], status=_after(attempts), last="no change made", note=summary[-300:])
        return False

    ok, detail = await asyncio.get_running_loop().run_in_executor(None, smoke_test)
    if not ok:
        log.warning("mechanic fix for %s failed smoke test; reverting. %s", bug["id"], detail[:200])
        _revert()
        _update_bug(bug["id"], status=_after(attempts), last="fix failed smoke test", smoke=detail[-400:])
        return False

    diffstat = _git("diff", "--cached", "--stat").stdout or _git("diff", "--stat").stdout
    sha = _commit(f"self-heal: fix {bug['tool']} ({bug['id']})\n\n{summary[:300]}")
    _update_bug(bug["id"], status="fixed", commit=sha, note=summary[-400:], fixed_at=datetime.now().isoformat(timespec="seconds"))
    log.info("mechanic fixed bug %s in commit %s\n%s", bug["id"], sha, diffstat[:400])
    return True


def _mechanic_prompt(bug: dict) -> str:
    return (
        "You are the maintenance engineer for Atlas, a voice assistant whose source code is in this folder "
        "(Python package `atlas/`, web UI in `ui/`). A defect was hit at runtime. Find the ROOT CAUSE and fix it "
        "in the source with a minimal, focused change. Do not refactor unrelated code, do not add features, do not "
        "touch `data/`, `config.yaml`, `config.local.yaml`, `PERSONA.md`, `persona.local.md` or `.venv`. Match the existing style. If the report is not a real "
        "code bug (e.g. a missing account/credential, or expected behaviour), make NO changes and briefly say why.\n\n"
        f"Bug report:\n{json.dumps({k: bug.get(k) for k in ('kind','tool','detail','request','context')}, indent=2)}\n\n"
        "After editing, sanity-check your change compiles (the harness runs a full smoke test afterwards). "
        "End with one sentence describing what you changed and why."
    )


# ============================================================== learning
def load_lessons() -> str:
    if LESSONS.exists():
        return LESSONS.read_text(encoding="utf-8").strip()
    return ""


def build_runtime_prompt() -> Path:
    """PERSONA.md plus everything Atlas has learned, written to one file the brain appends as its system prompt.

    PERSONA.md ships with placeholders rather than one person's details, so the project can be handed
    to someone else or published; the real names come from config at start-up.

    An install can drop a `persona.local.md` next to it (gitignored, same as config.local.yaml) to
    replace the personality entirely -- e.g. a different tone or address style -- without ever
    touching the shared file, so pulling updates from build_runtime_prompt's caller never conflicts
    with or overwrites someone's custom personality."""
    persona_path = ROOT / "persona.local.md"
    if not persona_path.exists():
        persona_path = ROOT / "PERSONA.md"
    persona = persona_path.read_text(encoding="utf-8")
    user = CONFIG.get("user", {}) or {}
    for token, value in (("{{USER}}", user.get("name") or "the user"),
                         ("{{ADDRESS_AS}}", user.get("address_as") or "sir"),
                         ("{{ROOT}}", str(ROOT)),
                         ("{{HUD_URL}}", _hud_url())):
        persona = persona.replace(token, str(value))
    persona = persona.replace("{{PLATFORM}}", _platform_notes())
    lessons = load_lessons()
    text = persona
    if lessons:
        text += ("\n\n## What you've learned about this user and yourself\n"
                 "These are durable notes from past interactions. Honour them.\n\n" + lessons + "\n")
    RUNTIME_PROMPT.write_text(text, encoding="utf-8")
    return RUNTIME_PROMPT


def _hud_url() -> str:
    """Where to send him when he asks to open Atlas on another device.

    The configured address if there is one, falling back to localhost. It must be https for
    anything but this machine: a browser withholds the microphone, location and notifications
    from an insecure origin, and localhost is the only exception.
    """
    from .config import CONFIG
    srv = CONFIG.get("server", {}) or {}
    pub = str(srv.get("public_url") or "").strip().rstrip("/")
    local = f"http://localhost:{srv.get('port', 8765)}"
    if not pub:
        return f"{local} (this machine only; no remote address is configured)"
    return f"{pub} from his other devices, or {local} on this one"


def _platform_notes() -> str:
    """What this machine can and cannot do, so Atlas never offers something that isn't there."""
    from .config import IS_MAC
    if not IS_MAC:
        return ("You are on Windows. Work email through the Outlook desktop app is available, and so is "
                "WhatsApp Desktop.")
    return ("You are on a Mac. Two differences from the Windows build, and you should never offer what "
            "isn't here: there is no Outlook integration (it needs the Windows desktop app), so work and "
            "school mail is unavailable unless that account is in Gmail or iCloud; and keyboard shortcuts "
            "are command-based, which is handled for you. Moving and resizing windows goes through macOS "
            "accessibility, so if a window will not move, it is a permission the user must grant in System "
            "Settings, and you should say so plainly once rather than retrying.")


def add_lesson(text: str) -> None:
    text = text.strip().lstrip("-").strip()
    if not text:
        return
    existing = load_lessons()
    if text.lower() in existing.lower():
        return
    with LESSONS.open("a", encoding="utf-8") as f:
        f.write(f"- {text}\n")
    log.info("learned: %s", text[:100])


async def reflect(exchange: str) -> None:
    """After a conversation, extract any durable lesson from it into lessons.md. Uses a cheap model."""
    if not CFG.get("learn", True) or len(exchange) < 60:
        return
    prompt = (
        "You maintain the long-term memory of a personal voice assistant called Atlas. Read the recent exchange "
        "between the user and Atlas below. Extract ONLY durable, reusable lessons: the user's stable preferences, "
        "corrections they made, facts about them or their contacts, or a better way to do a recurring task. "
        "Ignore one-off requests and small talk. Output at most 3 short bullet lines, each a single imperative fact "
        "(e.g. 'The user prefers short replies.', 'Mum's WhatsApp is saved as \"Mummy\".'). If there is nothing "
        "worth remembering, output exactly: NONE.\n\n=== EXCHANGE ===\n" + exchange[-6000:]
    )
    text = await _cheap_model(prompt, 90)
    if not text or text.strip().upper().startswith("NONE"):
        return
    for line in text.splitlines():
        line = line.strip().lstrip("-*•").strip()
        if line and len(line) > 6 and not line.upper().startswith("NONE"):
            add_lesson(line)
    if LESSONS.exists() and LESSONS.stat().st_size > MAX_LESSON_BYTES:
        await consolidate_lessons()


async def _cheap_model(prompt: str, timeout: float, model: str = "") -> str:
    """One-shot answer from the reflection model, with no tools and no session left behind."""
    from .brain import _claude_command
    # The prompt goes in on stdin: a Windows command line stops at 32K characters, and the lesson
    # file alone was more than twice that.
    cmd = _claude_command() + ["-p", "--no-session-persistence", "--model", model_id(model or CFG.get("reflect_model", "haiku")),
                               "--settings", str(ROOT / "atlas_settings.json"),   # no user plugins, as for the brain
                               "--strict-mcp-config", "--mcp-config", str(DATA / "no_mcp.json")]
    (DATA / "no_mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(ROOT), env=env, stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=timeout)
        return (out or b"").decode("utf-8", "replace").strip()
    except Exception:
        log.debug("cheap model call failed", exc_info=True)
        return ""


async def consolidate_lessons() -> bool:
    """Rewrite lessons.md into a short, de-duplicated list once it outgrows MAX_LESSON_BYTES.

    Every lesson is re-read on every turn. Appended forever, the file reached 73 KB (465 lines,
    many of them repeats or since-overruled), which slowed every reply and buried the rules that
    matter under stale ones. The old file is kept beside it, and a rewrite that looks wrong is
    thrown away rather than trusted.
    """
    old = load_lessons()
    prompt = (
        "Below are notes a personal assistant has learned about its user, oldest first. Rewrite them as ONE "
        "de-duplicated list of at most 90 short bullet lines, each starting with '- '. Merge repeats into one "
        "line. When two notes conflict, keep the LATER one. Keep every distinct fact about the user, the people "
        "in his life, his preferences and corrections, with names, spellings and dates exactly as written. Drop "
        "notes about past bugs or fixes, one-off events that are over, and anything that only restates another "
        "line. Output only the bullet lines, nothing else.\n\n=== NOTES ===\n" + old)
    text = await _cheap_model(prompt, 300, CFG.get("consolidate_model", "sonnet"))   # facts must survive: not the cheapest
    lines = [l.strip() for l in text.splitlines() if l.strip().startswith("- ")]
    new = "\n".join(lines) + "\n"
    if len(lines) < 20 or not 2000 < len(new) < len(old):
        log.warning("lesson consolidation gave an implausible result (%d lines, %d bytes); kept the old file",
                    len(lines), len(new))
        return False
    LESSONS.with_name(f"lessons.{datetime.now():%Y%m%d-%H%M}.bak").write_text(old + "\n", encoding="utf-8")
    LESSONS.write_text(new, encoding="utf-8")
    log.info("consolidated lessons: %d bytes -> %d (%d lines)", len(old), len(new), len(lines))
    return True
