"""Where is the user? Decides whether Atlas should speak aloud, push to the phone, or both.

Signals: laptop keyboard/mouse activity (free, local), a home/away flag set by iPhone Shortcut
automations, and whether the Atlas page is open on the phone.
"""
from __future__ import annotations
import ctypes
import json
import logging
import time
import subprocess
from datetime import datetime, timedelta

from .bus import BUS
from .config import CONFIG, DATA, IS_MAC

log = logging.getLogger("atlas.presence")
STATE_FILE = DATA / "presence.json"

_state = {"status": "home", "updated": None, "source": "default"}
phone_clients = 0          # websocket clients that are not on localhost (maintained by server.py)


def _load() -> None:
    try:
        _state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass


_load()


def laptop_idle_seconds() -> float:
    """Seconds since the keyboard or mouse was last touched. 0.0 when it cannot be determined,
    which reads as "at the desk" and so errs towards speaking rather than silently pushing."""
    if IS_MAC:
        return _mac_idle_seconds()

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    try:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return (ctypes.windll.kernel32.GetTickCount() - info.dwTime) / 1000.0
    except Exception:
        pass
    return 0.0


_idle_cache: tuple[float, float] = (0.0, 0.0)


def _mac_idle_seconds() -> float:
    """macOS keeps it in IOKit as HIDIdleTime (nanoseconds). Shelling out costs ~20 ms, and the
    scheduler asks often, so the answer is cached for a couple of seconds."""
    global _idle_cache
    now = time.time()
    if now - _idle_cache[0] < 2.0:
        return _idle_cache[1] + (now - _idle_cache[0])
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True,
                             text=True, timeout=5).stdout
        for line in out.splitlines():
            if "HIDIdleTime" in line:
                secs = int(line.rsplit("=", 1)[1].strip()) / 1_000_000_000
                _idle_cache = (now, secs)
                return secs
    except Exception:
        log.debug("mac idle lookup failed", exc_info=True)
    return 0.0


ACTIVITY_FILE = DATA / "activity.json"
WAKE_GAP = timedelta(hours=4)     # this long with no sign of him, starting overnight, then activity = he has woken up
_touched = False


def touch() -> None:
    """He asked Atlas something (laptop voice or phone), which counts as activity even when the keyboard is idle."""
    global _touched
    _touched = True


def _parse(iso: str | None) -> datetime | None:
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M") if iso else None
    except (TypeError, ValueError):
        return None


def track_wake(now: datetime | None = None) -> datetime | None:
    """Call on every scheduler tick. Wake-up = first laptop activity or request after a 4h+ gap that began overnight
    (9 pm to 8 am), so an afternoon nap or a day out doesn't count. Returns when he woke, if that was today."""
    global _touched
    now = now or datetime.now()
    try:
        act = json.loads(ACTIVITY_FILE.read_text(encoding="utf-8"))
    except Exception:
        act = {}
    idle_limit = float(CONFIG.get("proactive", {}).get("idle_minutes", 10)) * 60
    if _touched or laptop_idle_seconds() < idle_limit:
        _touched = False
        stamp = now.strftime("%Y-%m-%dT%H:%M")
        last = _parse(act.get("last_active"))
        if last and now - last >= WAKE_GAP and (last.hour >= 21 or last.hour < 8):
            act["woke"] = stamp
            log.info("wake-up detected at %s (last seen %s)", stamp, act.get("last_active"))
        if act.get("last_active") != stamp:
            act["last_active"] = stamp
            try:
                ACTIVITY_FILE.write_text(json.dumps(act), encoding="utf-8")
            except Exception:
                pass
    woke = _parse(act.get("woke"))
    return woke if woke and woke.date() == now.date() else None


def set_status(status: str, source: str = "phone") -> dict:
    status = "away" if status.lower().startswith("away") or status.lower() in ("left", "out", "gone") else "home"
    _state.update({"status": status, "updated": datetime.now().strftime("%Y-%m-%d %H:%M"), "source": source})
    try:
        STATE_FILE.write_text(json.dumps(_state), encoding="utf-8")
    except Exception:
        pass
    log.info("presence -> %s (%s)", status, source)
    BUS.emit({"type": "presence", **snapshot()})
    return snapshot()


_last_chip: str | None = None


def _location() -> str:
    from . import places
    return places.location_label(on_ready=announce)


def _fix_age_min() -> int | None:
    """Minutes since the phone last reported a location, or None if it never has."""
    from . import places
    here = places.where_am_i()
    return here.get("minutes_ago") if here.get("known") else None


def _chip_key() -> str:
    """Everything the chip shows. While "Away" its age counts too, so 26 hours doesn't sit there as 25."""
    label = _location()
    age = _fix_age_min()
    return f"{label}|{'' if label != 'Away' or age is None else (age // 30 if age < 90 else age // 60)}"


def announce() -> None:
    """Tell the screens the presence chip changed. Safe to call from any thread."""
    global _last_chip
    _last_chip = _chip_key()
    BUS.emit({"type": "presence", **snapshot()})


def refresh_if_changed() -> None:
    """Cheap enough for every scheduler tick: re-emits only when the chip would read differently, which also
    catches a fix going stale and the chip turning to "Away"."""
    if _chip_key() != _last_chip:
        announce()


def snapshot() -> dict:
    idle = laptop_idle_seconds()
    idle_limit = float(CONFIG.get("proactive", {}).get("idle_minutes", 10)) * 60
    return {"status": _state["status"], "updated": _state["updated"], "source": _state["source"],
            "laptop_idle_seconds": round(idle), "laptop_active": idle < idle_limit, "phone_open": phone_clients > 0,
            "delivery": delivery(), "location": _location(), "fix_age_min": _fix_age_min()}


def delivery() -> str:
    """'speak' | 'push' | 'both' for proactive messages."""
    idle_limit = float(CONFIG.get("proactive", {}).get("idle_minutes", 10)) * 60
    if _state["status"] == "away":
        return "push"
    if laptop_idle_seconds() < idle_limit:
        return "speak"
    return "both"


def should_speak() -> bool:
    return delivery() in ("speak", "both")


def should_push() -> bool:
    return delivery() in ("push", "both")
