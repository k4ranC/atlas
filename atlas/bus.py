"""Tiny async event bus. Everything the UI or voice needs to know flows through here."""
from __future__ import annotations
import asyncio
import json
import logging
import time
from typing import Any, Callable, Awaitable

log = logging.getLogger("atlas.bus")


class Bus:
    def __init__(self) -> None:
        self._subs: list[Callable[[dict], Awaitable[None] | None]] = []
        self.loop: asyncio.AbstractEventLoop | None = None
        self.state = "booting"
        self.state_since = time.time()
        self.last_headline = "What's on your mind?"
        self.cards: dict[str, dict] = {}
        self.status: dict[str, dict] = {}      # top-bar status (weather, habits, connections, changes): not Intelligence cards
        self.tools: list[dict] = []

    # States where something is actively mid-job and owns the display. A component finishing
    # its own work must not drag the UI back to idle out from under one of these.
    BUSY_STATES = ("listening", "transcribing", "thinking", "working")

    def go_idle(self, force: bool = False) -> None:
        """Return to idle, unless someone else is mid-job.

        The voice finishing a sentence used to reset the state unconditionally, which blanked
        the orb while the microphone was still recording: you start answering a question before
        the last of the reply has played, and the TTS queue drains underneath you.

        force is the escape hatch, for when the component that owned a busy state has died. The
        guard is what stops a crashed recording leaving the HUD saying "listening" forever.
        """
        if not force and self.state in self.BUSY_STATES:
            log.debug("not going idle: %s is still active", self.state)
            return
        self.emit({"type": "state", "state": "idle", "force": True})

    def subscribe(self, fn: Callable[[dict], Awaitable[None] | None]) -> None:
        self._subs.append(fn)

    def emit(self, event: dict[str, Any]) -> None:
        """Thread-safe emit. Callable from any thread."""
        if self.loop is None:
            return
        self.loop.call_soon_threadsafe(self._dispatch, event)

    def _dispatch(self, event: dict) -> None:
        t = event.get("type")
        if t == "state":
            self.state = event["state"]
            self.state_since = time.time()
        elif t == "headline":
            self.last_headline = event["text"]
        elif t == "card":
            if event.get("remove"):
                self.cards.pop(event["id"], None)
            else:
                self.cards[event["id"]] = event
        elif t == "status":
            if event.get("remove"):
                self.status.pop(event["id"], None)
            else:
                self.status[event["id"]] = event
        elif t == "tool":
            existing = next((x for x in self.tools if x.get("id") == event.get("id")), None)
            if existing:
                existing.update({k: v for k, v in event.items() if v is not None})
            else:
                self.tools.append(dict(event))
            self.tools = self.tools[-40:]
        elif t == "tools_clear":
            self.tools = []
        for fn in list(self._subs):
            try:
                r = fn(event)
                if asyncio.iscoroutine(r):
                    asyncio.ensure_future(r)
            except Exception:
                log.exception("subscriber failed for %s", json.dumps(event)[:200])

    def snapshot(self) -> dict:
        return {
            "type": "snapshot",
            "state": self.state,
            "headline": self.last_headline,
            "cards": list(self.cards.values()),
            "status": list(self.status.values()),
            "tools": self.tools,
        }


BUS = Bus()
