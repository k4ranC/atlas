"""Alarms that keep going until you actually answer.

A reminder is said once. An alarm is for waking you or catching you when it matters: Atlas speaks,
pushes to your phone, and keeps repeating with a louder tone each time until you say something.
Anything you say stops it, because if you are talking you are awake; it also gives up on its own so
it can never ring forever.
"""
from __future__ import annotations
import asyncio
import logging
import re
import time

from .bus import BUS
from .config import CONFIG

log = logging.getLogger("atlas.alarms")

# "I'm up", "okay okay", "stop", "I'm awake", "alright"...
ACK = re.compile(r"\b(i'?m up|i am up|i'?m awake|i am awake|awake|up now|stop|stop it|okay|ok|alright|"
                 r"all right|enough|got it|yes|shut up|turn it off|dismiss|snooze)\b", re.I)
SNOOZE = re.compile(r"\b(snooze|five more|5 more|ten more|10 more|a bit longer|later)\b", re.I)


class Alarm:
    """One ringing alarm. Owned by Core; only one rings at a time."""

    def __init__(self, core, text: str) -> None:
        self.core = core
        self.text = text
        self.started = time.time()
        self.rings = 0
        self.acknowledged = False
        self.hold_until = 0.0
        self.task: asyncio.Task | None = None

    @property
    def cfg(self) -> dict:
        return CONFIG.get("alarms", {}) or {}

    def start(self) -> None:
        self.task = asyncio.create_task(self._ring())

    async def _ring(self) -> None:
        # A gap is a chance to fall back asleep, so the first rings run back to back and the
        # pause only appears once he has plainly heard it and still not answered.
        gap = float(self.cfg.get("gap_seconds", 0.4))
        relent_after = int(self.cfg.get("relentless_rings", 12))
        interval = float(self.cfg.get("repeat_seconds", 8))
        give_up = float(self.cfg.get("give_up_minutes", 10)) * 60
        from .notify import notify_phone
        loop = asyncio.get_running_loop()
        BUS.emit({"type": "alarm", "ringing": True, "text": self.text})
        BUS.emit({"type": "headline", "text": "Alarm", "sub": self.text})
        # The phone always gets a real, noisy notification for an alarm, wherever you are.
        await loop.run_in_executor(None, notify_phone, self.text, "Alarm", "urgent")
        try:
            while not self.acknowledged and (time.time() - self.started) < give_up:
                while time.time() < self.hold_until and not self.acknowledged:
                    await asyncio.sleep(0.2)      # he has said the wake word: hush and let him finish his sentence
                if self.acknowledged:
                    break
                self.rings += 1
                # Each ring is a little more insistent than the last.
                self.core.voice.chime("alarm", level=min(1.0, 0.35 + 0.15 * self.rings))
                phrase = self.text if self.rings == 1 else self._nag()
                await self.core.voice.say(phrase)
                await self.core.voice.wait_until_done()
                if self.acknowledged:
                    break
                if self.rings < relent_after:
                    await asyncio.sleep(gap)
                else:
                    # Eased off: the gap is long enough for a plain "I'm up" without the wake word.
                    self.core.ears.arm_follow_up(max(1.0, interval - 1.5))
                    await asyncio.sleep(interval)
            if not self.acknowledged:
                log.info("alarm gave up after %d rings", self.rings)
                await self.core.voice.say("I'll stop there, sir.")
        except asyncio.CancelledError:
            pass
        finally:
            BUS.emit({"type": "alarm", "ringing": False})
            self.core.ringing = None

    NAGS = ("Are you awake, sir?", "Sir. Time to get up.", "Still waiting on you, sir.",
            "Up you get, sir.", "Sir, I do need an answer.", "Say 'I'm up' and I'll stop.",
            "Come along, sir.", "I'm not going away, sir.")

    def _nag(self) -> str:
        n = self.rings
        line = self.NAGS[(n - 2) % len(self.NAGS)]
        # Every few rings it says the alarm itself again, so he knows what he is being woken for.
        return f"{self.text} {line}" if n % 4 == 0 else line

    def hold(self, seconds: float) -> None:
        self.hold_until = time.time() + seconds
        self.core.voice.stop()

    def acknowledge(self) -> None:
        self.acknowledged = True
        if self.task and not self.task.done():
            self.task.cancel()
        BUS.emit({"type": "alarm", "ringing": False})
        log.info("alarm acknowledged after %d rings (%.0fs)", self.rings, time.time() - self.started)


def is_acknowledgement(text: str) -> bool:
    return bool(ACK.search(text or ""))


def wants_snooze(text: str) -> bool:
    return bool(SNOOZE.search(text or ""))
