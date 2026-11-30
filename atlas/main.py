"""Atlas entry point: wires ears, brain, voice, web server, scheduler and the tray icon."""
from __future__ import annotations
import asyncio
import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from difflib import SequenceMatcher
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .brain import Brain
from .bus import BUS
from .config import CONFIG, DATA, LOCAL_DATA, ROOT, IS_WIN, IS_MAC, ensure_dpi_aware
from .ears import Ears, Transcriber
from .notify import notify_phone
from .scheduler import Scheduler
from .server import create_app
from .voice import Voice

log = logging.getLogger("atlas")


def ends_with_a_question(reply: str) -> bool:
    """True when Atlas just asked something and is waiting for an answer.

    Turn-taking, not grammar: a question mark in the closing sentence or two means the ball is in
    his court, so the mic stays open. A question buried at the start of a long answer does not count.
    """
    tail = (reply or "").strip()[-160:]
    return "?" in tail


# Said while a task is running, these mean "drop it". Exact matches only: "stop the timer" is a
# request about a timer, not an instruction to abandon what I am doing.
_STOP_PHRASES = {"stop", "stop it", "stop that", "cancel", "cancel that", "cancel it", "forget it",
                 "forget that", "never mind", "nevermind", "leave it", "drop it", "abort", "shut up",
                 "be quiet", "quiet", "enough"}


DUPLICATE_WINDOW = 6.0    # seconds after a turn starts in which a repeat is treated as an echo
DUPLICATE_RATIO = 0.85    # ...and how alike it must be. The same words heard twice score ~1.0.
MIC_SOURCES = ("voice", "phone")  # the two microphones that can both overhear one sentence


def wants_to_stop(text: str) -> bool:
    """True when a request that arrives mid-task is really "abandon what you're doing"."""
    return (text or "").lower().strip(" .!?,") in _STOP_PHRASES


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = RotatingFileHandler(DATA / "atlas.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)
    for noisy in ("httpx", "httpcore", "uvicorn.access", "faster_whisper", "googleapiclient"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # "quic" logs a warning every time an HTTP/3 connection times out its keepalive, which is
    # routine and happens constantly: it was 45% of every line in the log, burying the entries
    # that actually mean something. Only real errors from it are worth keeping.
    for chatty in ("quic", "aioquic", "aioquic.quic", "urllib3.connectionpool"):
        logging.getLogger(chatty).setLevel(logging.ERROR)


_caffeinate = None


def keep_awake() -> None:
    """Stop the machine sleeping while Atlas runs (the display may still turn off).

    Windows has a flag for it; macOS has `caffeinate`, which holds the assertion for as long as
    it runs, so it is started as a child and dies with us.
    """
    global _caffeinate
    try:
        if IS_WIN:
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        elif IS_MAC and _caffeinate is None:
            _caffeinate = subprocess.Popen(["caffeinate", "-is"], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        log.debug("keep_awake failed", exc_info=True)


MIC_STATE = LOCAL_DATA / "mic.json"       # this machine's own toggle -- never shared, see config.py
VOICE_STATE = DATA / "voice.json"
RESUME_STATE = DATA / "resume.json"


class Core:
    def __init__(self) -> None:
        self.voice = Voice()
        self.transcriber = Transcriber()
        self.brain = Brain(speak=self.voice.say)
        self.ears = Ears(self.transcriber, on_utterance=self.handle_utterance, is_muted=self._suppressed, on_wake=self._on_wake,
                         on_window_expired=self._listening_window_closed)
        self.scheduler = Scheduler(self)
        if (CONFIG.get("plans", {}) or {}).get("ambient"):
            from .plans import Ambient
            self.ambient = Ambient(self.transcriber)
            self.ambient.start()
            self.ears.ambient_sink = self.ambient.submit
        self._utterance_lock = asyncio.Lock()
        self._current_text = ""
        self._current_started = 0.0
        self._current_source = ""
        self._turn_in_flight = False          # true from the moment an utterance is accepted until it's answered
        self._waiting = 0                     # requests queued behind the one running
        self._max_queued = int((CONFIG.get("brain", {}) or {}).get("max_queued", 2))
        self.ringing = None                  # the alarm currently going off, if any
        self._hotkey_staged: list[str] = []   # screen captures the shortcut staged for the next thing he says
        self._reflect_buffer: list[str] = []
        self._reflect_task: asyncio.Task | None = None
        self.ears.set_listening(self._saved_listening())
        self.voice.output_muted = self._saved_voice_muted()

    @property
    def listening(self) -> bool:
        return self.ears.listening

    def _suppressed(self) -> bool:
        """Transient: ignore the mic while Atlas talks so he doesn't answer himself."""
        # An alarm is the one time the mic stays live while Atlas talks: the wake word must cut through it.
        return self.voice.speaking.is_set() and self.ringing is None

    def set_listening(self, on: bool) -> bool:
        """The one microphone switch, shared by the tray icon and the HUD button."""
        on = bool(on)
        self.ears.set_listening(on)
        try:
            MIC_STATE.write_text(json.dumps({"listening": on}), encoding="utf-8")
        except Exception:
            log.debug("could not persist mic state", exc_info=True)
        log.info("microphone switched %s", "on" if on else "off")
        BUS.emit({"type": "mic", "listening": on})
        BUS.emit({"type": "toast", "text": "MICROPHONE LIVE" if on else "MICROPHONE OFF · DEVICE RELEASED"})
        return on

    @staticmethod
    def _saved_listening() -> bool:
        """A privacy switch should survive a restart, so off stays off."""
        try:
            return bool(json.loads(MIC_STATE.read_text(encoding="utf-8"))["listening"])
        except Exception:
            return True

    def _on_wake(self) -> None:
        if self.ringing is not None:
            self.ringing.hold(20)
        self.voice.stop()
        self.voice.chime("wake")
        BUS.emit({"type": "chime"})
        BUS.emit({"type": "headline", "text": "Listening.", "sub": "Go ahead."})
        BUS.emit({"type": "state", "state": "listening"})

    def _listening_window_closed(self) -> None:
        """The microphone was open and nothing was said. Throw away anything grabbed for it.

        The screen shortcut captures first and listens second, so if he presses it and then thinks
        better of it, a picture of whatever he was looking at is left on the attachment strip --
        and rides along with whatever he says half an hour later, about something else entirely.
        Only what the shortcut itself staged is dropped; a photo he dropped in by hand stays.
        """
        staged, self._hotkey_staged = self._hotkey_staged, []
        if not staged:
            return
        from . import attachments
        gone = attachments.drop_paths(staged)
        if gone:
            log.info("nothing was said after the screen shortcut; dropped %d capture(s)", gone)
            BUS.emit({"type": "attachments_used"})

    async def handle_utterance(self, text: str, source: str = "voice", speaker: str | None = None, speak: bool = True, device: str | None = None) -> str:
        text = (text or "").strip()
        if not text:
            return ""
        low = text.lower().strip(" .!?")
        if source != "scheduler":
            from . import presence
            presence.touch()                      # a request from him is a sign he is up (see presence.track_wake)
        # Atlas's own voice coming back through a mic (phone page, laptop follow-up window) must never count as a request.
        if source in ("voice", "phone") and self.voice.sounds_like_me(text):
            log.info("ignoring echo of my own speech from %s: %r", source, text)
            if self.ears.last_was_follow_up:
                # the echo used up the listening window, so give him his answer time back
                self.ears.arm_follow_up(self.ears.question_follow_up_seconds)
            BUS.emit({"type": "state", "state": "idle" if not self.brain.busy else "working"})
            return ""
        # An alarm is ringing: anything you say means you're awake, so silence it first and carry on.
        if self.ringing is not None:
            from . import alarms
            ring, self.ringing = self.ringing, None
            ring.acknowledge()
            self.voice.stop()
            if alarms.wants_snooze(text):
                await self._snooze(ring.text)
                return ""
            if alarms.is_acknowledgement(text) and len(low.split()) <= 4:
                await self.voice.say("Good, sir.")
                BUS.emit({"type": "state", "state": "idle"})
                return ""
            # anything else was a real request; fall through and answer it
            self.voice.stop()
            await self.brain.hard_interrupt("interrupted")
            BUS.emit({"type": "state", "state": "idle"})
            return ""
        # The laptop mic and the phone page often hear the same sentence a second apart; keep the first.
        # Only a near-identical repeat within seconds counts: at 0.55 this ate real follow-ups, because
        # "what's the weather" and "what's the time" score 0.71 while being entirely different questions.
        if self._current_text and time.time() - self._current_started < DUPLICATE_WINDOW:
            sim = SequenceMatcher(None, low, self._current_text.lower()).ratio()
            if self._turn_in_flight and sim > DUPLICATE_RATIO:
                log.info("dropping duplicate utterance from %s (%.2f similar): %r", source, sim, text)
                return ""
            # Two microphones, one room. When the laptop and the phone page transcribe the same
            # sentence differently — one catching only half of it — the similarity test above sees
            # two unrelated requests and answers both. He cannot say two different things to two
            # devices inside six seconds, so the second arrival is the same speech, not a new one.
            # Deliberately not gated on _turn_in_flight: a short first answer can be finished and
            # the flag cleared before the slower microphone has even finished transcribing.
            if source != self._current_source and source in MIC_SOURCES and self._current_source in MIC_SOURCES:
                if source == "voice" and self._current_source == "phone" and sim < 0.6:
                    # The phone's browser recogniser beat the laptop's Whisper to it but heard
                    # nonsense ("Kanyu M Kanyu M"). Whisper is the better ear, so it wins:
                    # abandon the answer to the garbage and act on what was really said.
                    log.info("phone transcript looks garbled (%.2f similar); using the laptop's: %r", sim, text)
                    if self.brain.busy:
                        self.voice.stop()
                        await self.brain.hard_interrupt("misheard")
                else:
                    log.info("dropping second copy of the same speech from %s (%s heard it first): %r", source, self._current_source, text)
                    return ""
        # Some things never need the model. Answering them here costs a millisecond instead of
        # several seconds and a slice of the usage limit; anything not matched outright falls
        # through untouched, because a wrong instant answer is worse than a slow right one.
        if source in ("voice", "phone", "text") and not self.brain.busy:
            try:
                from . import quick
                fast = quick.answer(text, self)
            except Exception:
                log.debug("quick answer failed; using the brain", exc_info=True)
                fast = None
            if fast:
                # Recorded even for this instant path: the laptop mic and the phone page can both
                # hear the same short question, and without this the second copy raced in during
                # the await below (voice.say) and got answered a second time, unmatched by anything.
                self._current_text, self._current_started, self._turn_in_flight = text, time.time(), True
                self._current_source = source
                try:
                    log.info("answered locally: %r -> %r", text[:50], fast[:50])
                    BUS.emit({"type": "transcript", "text": text, "speaker": speaker})
                    BUS.emit({"type": "headline", "text": fast, "sub": ""})
                    BUS.emit({"type": "assistant_done", "text": fast})
                    if speak:
                        await self.voice.say(fast)
                        await self.voice.wait_until_done()
                    BUS.go_idle(force=True)
                    return fast
                finally:
                    self._turn_in_flight = False

        # A second request while one is running used to destroy the first. Only an explicit "stop"
        # does that now; anything else waits its turn, so asking a question mid-task costs nothing.
        queued = False
        if self.brain.busy and source in ("voice", "phone", "text"):
            if wants_to_stop(text):
                log.info("explicit stop from %s: abandoning current task", source)
                self.voice.stop()
                BUS.emit({"type": "toast", "text": "STOPPED"})
                await self.brain.hard_interrupt("stopped")
                BUS.emit({"type": "state", "state": "idle"})
                return ""
            if self._current_source == "scheduler":
                # A background check (a Minerva sweep can run half an hour) never makes him wait:
                # it is dropped, and simply runs again at its next slot.
                log.info("he asked for something: stopping the background check to answer")
                await self.brain.hard_interrupt("barge-in")
            else:
                if self._waiting >= self._max_queued:
                    log.info("queue full (%d); dropping %r", self._waiting, text)
                    if speak:
                        await self.voice.say("My hands are full, sir. Ask me again in a moment.")
                    return ""
                self._waiting += 1
                queued = True
                log.info("queued behind the running task (%d waiting): %r", self._waiting, text)
                BUS.emit({"type": "toast", "text": "QUEUED · FINISHING CURRENT TASK"})
                if speak:
                    # The voice queue is FIFO, so this lands once the current answer has been spoken.
                    await self.voice.say("One moment, sir. I'll do that next.")
        try:
            async with self._utterance_lock:
                if queued:
                    self._waiting -= 1
                    queued = False
                self._current_text = text
                self._current_started = time.time()
                self._current_source = source
                self._turn_in_flight = True
                # A staged photo, video or document rides along with this turn, then the strip is cleared.
                from . import attachments
                extra = attachments.describe_for_brain()
                if extra:
                    text_for_brain = text + extra
                    attachments.clear()
                    BUS.emit({"type": "attachments_used"})
                else:
                    text_for_brain = text
                self.voice.stop()
                if source != "scheduler":
                    # No subtitle: the transcript below already shows the request. The HUD fills this line
                    # with a live "model · seconds" clock while the turn runs.
                    from .brain import asking_label
                    BUS.emit({"type": "headline", "text": asking_label(text), "sub": ""})
                reply = await self.brain.ask(text_for_brain, source=source, speak=speak, speaker=speaker, device=device)
                if speak:
                    await self.voice.wait_until_done()
                # Only hold the mic open when Atlas asked something: then he can answer straight away.
                # Otherwise the turn is over and it takes the wake word again, so the room isn't live.
                if source in ("voice", "phone", "scheduler") and speak and ends_with_a_question(reply):
                    self.ears.arm_follow_up(self.ears.question_follow_up_seconds)
                # Pages on other devices (MacBook, phone) have their own mic; tell them to reopen it too.
                # Typed turns never reopen a mic: he is typing his answer.
                if source in ("voice", "phone") and speak and ends_with_a_question(reply):
                    BUS.emit({"type": "listen"})
                BUS.emit({"type": "state", "state": "idle"})
        finally:
            if queued:
                self._waiting -= 1
            self._turn_in_flight = False
        if source in ("voice", "phone", "text") and reply:
            self._queue_reflection(f"User: {text}\nAtlas: {reply}")
        return reply

    def set_voice_muted(self, muted: bool) -> bool:
        """Mute or unmute Atlas speaking aloud (independent of the microphone). Persisted across restarts."""
        muted = bool(muted)
        self.voice.output_muted = muted
        if muted:
            self.voice.stop()
        try:
            VOICE_STATE.write_text(json.dumps({"muted": muted}), encoding="utf-8")
        except Exception:
            log.debug("could not persist voice-mute state", exc_info=True)
        BUS.emit({"type": "voice", "muted": muted})
        BUS.emit({"type": "toast", "text": "ATLAS MUTED · TEXT ONLY" if muted else "ATLAS VOICE ON"})
        log.info("voice output %s", "muted" if muted else "on")
        return muted

    @staticmethod
    def _saved_voice_muted() -> bool:
        try:
            return bool(json.loads(VOICE_STATE.read_text(encoding="utf-8"))["muted"])
        except Exception:
            return False

    def request_restart(self, reason: str = "", continue_note: str = "") -> None:
        """Come back up after exiting.

        Exit code 42 tells the run.ps1 wrapper to relaunch, but Atlas is not always started through
        it (a bare `python -m atlas.main`, or a wrapper that has since died). Relying on that alone
        meant a self-restart could take Atlas down for good, so we also hand a detached relauncher
        the job: whichever gets there first wins, and the loser finds the port taken and gives up.
        continue_note, if given, is what Atlas should pick up and finish after it comes back."""
        log.info("restart requested: %s", reason)
        from . import changes
        changes.record(reason)
        self._spawn_relauncher()
        try:
            if continue_note:
                RESUME_STATE.write_text(json.dumps({"note": continue_note, "at": time.time()}), encoding="utf-8")
        except Exception:
            log.debug("could not save resume note", exc_info=True)
        def _go():
            import os
            os._exit(42)

        try:
            asyncio.get_running_loop().create_task(self._finish_speaking_then_exit(_go))
        except RuntimeError:
            _go()

    async def _finish_speaking_then_exit(self, go) -> None:
        """Never cut Atlas off mid-sentence to restart.

        restart_atlas is a tool call, so the sentence announcing the restart is usually still being
        written when this runs. Wait for the turn to finish and the speech queue to drain before
        pulling the plug, with a hard cap so a stuck turn can't strand the restart.
        """
        deadline = time.time() + float(CONFIG.get("brain", {}).get("restart_grace_seconds", 45))
        try:
            while time.time() < deadline and (self.brain.busy or self.voice.speaking.is_set()):
                await asyncio.sleep(0.25)
            await asyncio.sleep(0.6)      # let the sound card play out the last few hundred ms
        except Exception:
            log.debug("waiting to finish speaking failed", exc_info=True)
        log.info("finished speaking; restarting now")
        go()

    def _queue_reflection(self, exchange: str) -> None:
        """Lessons are distilled from a batch of exchanges, not one per turn: a single pass every few
        minutes costs one model call instead of one per sentence, and it sees more context to learn from."""
        self._reflect_buffer.append(exchange)
        if self._reflect_task is None or self._reflect_task.done():
            self._reflect_task = asyncio.create_task(self._reflect_soon())

    def _spawn_relauncher(self) -> None:
        """Start a detached helper that waits for this process to die, then starts Atlas again."""
        import os
        import subprocess
        from .config import ROOT
        pid = os.getpid()
        try:
            if IS_WIN:
                script = ROOT / "scripts" / "run.ps1"
                cmd = ("try { Wait-Process -Id %d -Timeout 120 } catch {}; Start-Sleep -Seconds 2; "
                       "& '%s' -Quiet" % (pid, script))
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                                  "-ExecutionPolicy", "Bypass", "-Command", cmd],
                                 cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True, creationflags=flags)
            else:
                # Wait for this pid to disappear, then start again. setsid detaches it from us so
                # it survives our exit, which is the whole point of a relauncher.
                script = ROOT / "scripts" / "run.sh"
                sh = f'while kill -0 {pid} 2>/dev/null; do sleep 1; done; sleep 2; exec "{script}" --quiet'
                subprocess.Popen(["/bin/sh", "-c", sh], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True, start_new_session=True)
            log.info("relauncher armed")
        except Exception:
            log.exception("could not arm the relauncher; restart may not come back")

    async def _reflect_soon(self) -> None:
        await asyncio.sleep(float(CONFIG.get("selfheal", {}).get("reflect_after_seconds", 300) or 300))
        while self.brain.busy or self.voice.speaking.is_set():
            await asyncio.sleep(10)           # never compete with a live request
        batch, self._reflect_buffer = self._reflect_buffer[-20:], []
        if not batch:
            return
        try:
            from . import selfheal
            await selfheal.reflect("\n\n".join(batch))
        except Exception:
            log.debug("reflection failed", exc_info=True)

    def start_alarm(self, text: str) -> None:
        """Ring until answered. Replaces any alarm already going."""
        from .alarms import Alarm
        if self.ringing is not None:
            self.ringing.acknowledge()
        self.ringing = Alarm(self, text)
        self.ringing.start()
        # No follow-up window here: it would trip on the alarm's own voice. The wake word cuts through instead,
        # and once the rings ease off the alarm opens a window in each gap itself.

    async def _snooze(self, text: str) -> None:
        mins = float(CONFIG.get("alarms", {}).get("snooze_minutes", 5))
        from . import reminders as rem
        from datetime import timedelta
        rem.add(text, datetime.now() + timedelta(minutes=mins), mode="alarm")
        await self.voice.say(f"Snoozed, sir. I'll wake you in {mins:g} minutes.")

    async def announce(self, text: str, push: bool = False, title: str = "Atlas", urgent: bool = False) -> None:
        """Proactive message without a wake word (reminders, heads-ups). Presence decides speak vs push."""
        from . import presence
        mode = presence.delivery()
        log.info("announce (%s%s): %s", mode, ", urgent" if urgent else "", text[:80])
        if mode in ("speak", "both"):
            await self.voice.say(text)
        if push:
            # Anything time-critical reaches the phone properly even while you're at the desk;
            # only routine chatter is downgraded to a silent record.
            priority = "urgent" if urgent else ("high" if mode in ("push", "both") else "low")
            await asyncio.get_running_loop().run_in_executor(None, notify_phone, text, title, priority)

    def _watch_state_for_overlay(self) -> None:
        """Mirror Atlas's state onto the little on-screen badge.

        Only while the HUD itself is not the window you are looking at: if it is already in front
        of you, the badge is just a second copy of what the orb is telling you.
        """
        from .overlay import OVERLAY

        def on_event(ev: dict):
            if ev.get("type") != "state":
                return None
            state = ev.get("state", "")
            if state in ("idle", "offline"):
                OVERLAY.hide()
                return None
            try:
                from .integrations import desktop
                front = (desktop.active_window() or {}).get("title", "")
            except Exception:
                front = ""
            if "atlas" in front.lower() or "atlas" in front.lower():
                OVERLAY.hide()
            else:
                OVERLAY.on_state(state)
            return None

        BUS.subscribe(on_event)
        OVERLAY.start()

    def _register_hotkeys(self) -> None:
        """Shortcuts that ask about the screen without the wake word.

        Two ways in, because they answer different questions. One captures the screen and then
        listens, for "what is this error" said out loud. The other needs no voice at all: it reads
        whatever he has highlighted and explains it, which is the one that matters when he is
        reading something dense and does not want to say any of it aloud.
        """
        from .hotkeys import HOTKEYS

        def screen_for_cursor() -> tuple[bytes, dict]:
            """Capture the monitor the pointer is on, not the whole desk.

            The question is always about the screen he is looking at, and his second monitor is
            above the first, so a combined capture is a tall image of mostly the wrong screen.
            """
            from . import glance
            from .integrations import desktop
            where = glance.cursor()
            mss_index = 0
            if where.get("screen"):
                match = next((m for m in desktop.screens() if m["number"] == where["screen"]), None)
                mss_index = (match or {}).get("mss_index") or 0
            return desktop.screenshot_png(1800, mss_index), where

        def ask_screen() -> None:
            from . import attachments, glance
            png, where = screen_for_cursor()
            staged = []
            ok, _, path = attachments.stage(png, "screen.png")
            if ok:
                staged.append(path)
            crop = glance.crop_around_cursor()
            if crop.get("path"):
                try:
                    ok, _, path = attachments.stage(Path(crop["path"]).read_bytes(), "under_the_cursor.png")
                    if ok:
                        staged.append(path)
                except OSError:
                    log.debug("could not stage the cursor crop", exc_info=True)
            # Remembered so they can be thrown away again if he says nothing, rather than riding
            # along with whatever he happens to ask next.
            self._hotkey_staged = staged
            BUS.emit({"type": "state", "state": "listening"})
            BUS.emit({"type": "toast", "text": "SCREEN CAPTURED · ASK AWAY"})
            from .overlay import OVERLAY
            OVERLAY.show("listening")
            # No wake word: the mic simply opens for a few seconds, exactly as it does when he is
            # answering a question Atlas asked.
            self.ears.arm_follow_up(12)

        def explain_selection() -> None:
            from . import attachments, glance
            ctx = glance.context()
            sel = (ctx.get("selected_text") or "").strip()
            crop = ctx.get("around_cursor") or {}
            if crop.get("path"):
                try:
                    attachments.stage(Path(crop["path"]).read_bytes(), "under_the_cursor.png")
                except OSError:
                    log.debug("could not stage the cursor crop", exc_info=True)
            if sel:
                ask = ("[SCREEN] Explain what I have highlighted, in plain English, briefly. "
                       f"The selected text is:\n\n{sel}")
            else:
                png, _ = screen_for_cursor()
                attachments.stage(png, "screen.png")
                ask = ("[SCREEN] Nothing is highlighted. Look at what is under my cursor in the "
                       "attached images and explain what it is, briefly.")
            where = ctx.get("cursor") or {}
            if where.get("window"):
                ask += f"\n\n(I am in: {where['window']})"
            BUS.emit({"type": "toast", "text": "READING THE SELECTION" if sel else "LOOKING AT YOUR SCREEN"})
            asyncio.run_coroutine_threadsafe(
                self.handle_utterance(ask, source="text"), BUS.loop)

        def hush() -> None:
            """One key that stops him: quiet, and nothing of his left drawn on the screen."""
            from .pointer import POINTER
            self.voice.stop()
            POINTER.clear()
            BUS.emit({"type": "toast", "text": "QUIET"})

        cfg = CONFIG.get("hotkeys", {}) or {}
        HOTKEYS.add("ask about the screen", cfg.get("ask_screen", ""), ask_screen)
        HOTKEYS.add("explain the selection", cfg.get("explain_selection", ""), explain_selection)
        HOTKEYS.add("hush", cfg.get("hush", ""), hush)
        HOTKEYS.start()

    def _register_senders(self) -> None:
        """Teach the outbox how to actually send each kind of thing.

        The dispatch happens here rather than by handing the draft back to the model, so what goes
        out is byte for byte what was on the screen when the button was clicked -- there is no
        second chance for it to be rephrased on the way.
        """
        from . import outbox

        def mail(d: dict) -> str:
            acct = (d.get("account") or "").strip().lower()
            if acct.startswith("icloud") or acct == "icloud":
                from .integrations import icloud
                return icloud.mail_send(d["to"], d["subject"], d["body"])
            if acct and acct not in ("gmail", "google"):
                from .integrations import outlook
                return outlook.send_mail(d["to"], d["subject"], d["body"], d["account"], d.get("cc") or None)
            from .integrations import google
            return google.gmail_send(d["to"], d["subject"], d["body"], d.get("cc") or None)

        def whats(d: dict) -> str:
            from .integrations import whatsapp
            return whatsapp.send_message(d["to"], d["body"])

        outbox.register_sender("email", mail)
        outbox.register_sender("whatsapp", whats)

    async def _run_whatsapp_bridge(self) -> None:
        """Keep wa_bridge/bridge.js running once it has been linked (data/wa_auth exists); it forwards WhatsApp
        messages to /api/whatsapp_in. Waits first so a copy left over from before a restart has exited."""
        node = shutil.which("node")
        # He can switch the link off (no bridge, no QR card) until he asks for it back: data/wa_bridge_paused.
        paused = ROOT / "data" / "wa_bridge_paused"
        if not node or not (ROOT / "wa_bridge" / "node_modules").is_dir() or not (ROOT / "data" / "wa_auth").is_dir() \
                or paused.exists():
            return
        await asyncio.sleep(8)
        env = {**os.environ, "ATLAS_PID": str(os.getpid())}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        while True:
            with open(ROOT / "data" / "wa_bridge.log", "ab") as out:
                proc = await asyncio.get_running_loop().run_in_executor(None, lambda: subprocess.Popen(
                    [node, "bridge.js"], cwd=str(ROOT / "wa_bridge"), env=env, stdin=subprocess.DEVNULL,
                    stdout=out, stderr=out, creationflags=flags))
                await asyncio.get_running_loop().run_in_executor(None, proc.wait)
            if proc.returncode == 3:
                # WhatsApp dropped the linked device: a dead session can never log in again, so set it
                # aside (kept, not deleted) and the next run shows a fresh QR card on the HUD.
                auth = ROOT / "data" / "wa_auth"
                if auth.is_dir():
                    auth.rename(auth.with_name(f"wa_auth.loggedout-{int(time.time())}"))
                log.warning("WhatsApp logged the bridge out; showing a QR to relink")
                from .notify import notify_phone
                notify_phone("WhatsApp unlinked me. Scan the QR on the HUD (WhatsApp > Linked devices > Link a device) to reconnect.")
            await asyncio.sleep(10)
            if paused.exists():
                return

    async def run(self) -> None:
        BUS.loop = asyncio.get_running_loop()
        # Before any window exists, because it cannot be changed afterwards: without it the
        # pixel coordinates Atlas reads off a screenshot and the ones he can draw at or click
        # disagree by the display's scale factor.
        ensure_dpi_aware()
        keep_awake()
        self._watch_state_for_overlay()
        self._register_hotkeys()
        self._register_senders()
        self.voice.start()
        # Render the stock acknowledgements up front so the first thing Atlas says comes back instantly.
        from .brain import ACKS
        asyncio.create_task(self.voice.prewarm(list(ACKS) + ["Yes, sir?", "Stopped, sir.", "Very good, sir."]))
        BUS.emit({"type": "state", "state": "idle"})
        # heavy models load off the loop
        threading.Thread(target=self._load_models, daemon=True, name="models").start()
        self.scheduler.start()
        asyncio.create_task(self._run_whatsapp_bridge())
        try:
            await self.brain.start()
        except Exception as e:
            log.error("brain failed to start: %s", e)
        cfg = CONFIG["server"]
        config = uvicorn.Config(create_app(self), host=cfg["host"], port=int(cfg["port"]), log_level="warning", ws_max_size=32 * 1024 * 1024)
        server = uvicorn.Server(config)
        log.info("HUD at http://localhost:%s", cfg["port"])
        # The desktop app's tray can take over this one's switches (desktop.python_tray: false).
        if not IS_MAC and (CONFIG.get("desktop") or {}).get("python_tray", True):  # pystray's macOS backend must own the main thread, which the event loop has
            threading.Thread(target=self._tray, daemon=True, name="tray").start()
        await server.serve()

    def _load_models(self) -> None:
        try:
            self.transcriber.load()
        except Exception:
            log.exception("whisper failed to load; voice input disabled")
            return
        self.ears.start()
        self.ears.ready.wait(120)
        BUS.emit({"type": "mic", "listening": self.listening})
        BUS.emit({"type": "voice", "muted": self.voice.output_muted})
        BUS.emit({"type": "toast", "text": "VOICE READY · SAY \"HEY ATLAS\"" if self.listening else "VOICE READY · MICROPHONE OFF"})
        log.info("voice pipeline ready (microphone %s)", "on" if self.listening else "off")
        self._resume_after_restart()

    def _resume_after_restart(self) -> None:
        """If Atlas restarted itself mid-task, pick up where it left off."""
        try:
            if not RESUME_STATE.exists():
                return
            data = json.loads(RESUME_STATE.read_text(encoding="utf-8"))
            RESUME_STATE.unlink(missing_ok=True)
            note, at = data.get("note", ""), data.get("at", 0)
            if not note or time.time() - at > 900:      # ignore stale notes (>15 min)
                return
            log.info("resuming after restart: %s", note[:100])
            prompt = ("[CONTINUATION] You just restarted yourself to apply a change, which is now live. "
                      "Continue what you were doing and finish it: " + note)
            asyncio.run_coroutine_threadsafe(self.handle_utterance(prompt, source="scheduler", speak=True), BUS.loop)
        except Exception:
            log.debug("resume-after-restart failed", exc_info=True)

    def _tray(self) -> None:
        try:
            import pystray
            from PIL import Image
            from .config import ROOT
            icon_img = Image.open(ROOT / "ui" / "icon.png")
            port = CONFIG["server"]["port"]

            def toggle_mute(icon, item):
                self.set_listening(not self.listening)

            def quit_(icon, item):
                icon.stop()
                import os
                os._exit(0)

            menu = pystray.Menu(
                pystray.MenuItem("Open Atlas", lambda i, _: webbrowser.open(f"http://localhost:{port}")),
                pystray.MenuItem(lambda _: "Turn microphone on" if not self.listening else "Turn microphone off", toggle_mute),
                pystray.MenuItem(lambda _: "Unmute Atlas' voice" if self.voice.output_muted else "Mute Atlas' voice",
                                 lambda i, _: self.set_voice_muted(not self.voice.output_muted)),
                pystray.MenuItem("Quit", quit_),
            )
            pystray.Icon("Atlas", icon_img, "Atlas", menu).run()
        except Exception:
            log.debug("tray icon unavailable", exc_info=True)


def main() -> None:
    setup_logging()
    log.info("Atlas starting")
    core = Core()
    try:
        asyncio.run(core.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
