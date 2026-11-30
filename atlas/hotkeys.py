"""Global keyboard shortcuts, so Atlas can be asked about the screen without saying his name.

The wake word is the right way in when his hands are busy. It is the wrong way in when he is in
a meeting, in a quiet library, or looking at something he wants to ask about *right now* -- and
"hey Atlas, what does this error mean" also has to describe which error, when the answer is
simply the thing under his cursor.

A hotkey fixes both: it is silent, and it fires at a moment that says where to look. Pressing one
captures what is on screen at that instant and hands it to the brain, so the question and its
context arrive together.

Windows only, because this registers hotkeys through the Win32 API. macOS has no equivalent that
does not pull in another dependency and ask for Accessibility permissions, so there it quietly
does nothing and the wake word remains the way in.
"""
from __future__ import annotations
import ctypes
import logging
import threading
from typing import Callable

from .config import CONFIG, IS_WIN

# ctypes.wintypes does not exist off Windows, and MSG (which the message loop needs) lives there.
if IS_WIN:
    from ctypes import wintypes
else:
    wintypes = None

log = logging.getLogger("atlas.hotkeys")

WM_HOTKEY = 0x0312
MOD = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004,
       "win": 0x0008, "cmd": 0x0008, "super": 0x0008}
MOD_NOREPEAT = 0x4000           # holding the keys down fires once, not forty times a second
NAMED_KEYS = {"space": 0x20, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B,
              "esc": 0x1B, "backspace": 0x08, "insert": 0x2D, "delete": 0x2E,
              "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
              "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
              "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, ";": 0xBA,
              "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF, "\\": 0xDC}


def parse(combo: str) -> tuple[int, int] | None:
    """"ctrl+alt+j" -> (modifier mask, virtual key code). None if it cannot be read."""
    parts = [p.strip().lower() for p in str(combo or "").split("+") if p.strip()]
    if len(parts) < 2:
        return None                                  # a bare key would hijack normal typing
    mods, key = 0, None
    for p in parts:
        if p in MOD:
            mods |= MOD[p]
        elif key is None:
            key = p
        else:
            return None                              # two non-modifier keys: not a combination
    if key is None or not mods:
        return None
    if len(key) == 1 and (key.isalnum()):
        return mods | MOD_NOREPEAT, ord(key.upper())
    if key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        return mods | MOD_NOREPEAT, 0x6F + int(key[1:])
    if key in NAMED_KEYS:
        return mods | MOD_NOREPEAT, NAMED_KEYS[key]
    return None


class Hotkeys:
    """Registers shortcuts and runs the message loop they are delivered to.

    Win32 delivers WM_HOTKEY to the thread that registered the hotkey, so registration and the
    loop have to happen on the same thread -- hence a thread of its own rather than a call from
    wherever Atlas happens to be starting up.
    """

    def __init__(self) -> None:
        cfg = CONFIG.get("hotkeys", {}) or {}
        self.enabled = bool(cfg.get("enabled", True)) and IS_WIN
        self._wanted: list[tuple[str, str, Callable[[], None]]] = []
        self._thread: threading.Thread | None = None
        self._registered: list[str] = []

    def add(self, name: str, combo: str, fn: Callable[[], None]) -> None:
        """Queue a shortcut. Call before start(); after that the loop owns the registrations."""
        if combo:
            self._wanted.append((name, combo, fn))

    def start(self) -> None:
        if not self.enabled or self._thread or not self._wanted:
            if not self.enabled and self._wanted:
                log.info("global shortcuts are off or unsupported here; the wake word still works")
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="hotkeys")
        self._thread.start()

    @property
    def active(self) -> list[str]:
        return list(self._registered)

    def _run(self) -> None:
        u32 = ctypes.windll.user32
        handlers: dict[int, tuple[str, Callable[[], None]]] = {}
        for i, (name, combo, fn) in enumerate(self._wanted, start=1):
            spec = parse(combo)
            if not spec:
                log.warning("cannot read the shortcut %r for %s; skipping it", combo, name)
                continue
            mods, vk = spec
            if not u32.RegisterHotKey(None, i, mods, vk):
                # Almost always another application already owns the combination. Worth saying
                # once, in the log, rather than silently having a shortcut that does nothing.
                log.warning("%s is already taken by something else; %s is not available",
                            combo, name)
                continue
            handlers[i] = (name, fn)
            self._registered.append(f"{name}: {combo}")
        if not handlers:
            log.info("no global shortcuts registered")
            return
        log.info("global shortcuts ready (%s)", ", ".join(self._registered))

        msg = wintypes.MSG()
        try:
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message != WM_HOTKEY:
                    continue
                entry = handlers.get(msg.wParam)
                if not entry:
                    continue
                name, fn = entry
                log.info("shortcut: %s", name)
                # On its own thread, so a handler that takes a moment (a screen capture, say)
                # cannot block the loop and swallow the next press.
                threading.Thread(target=_guarded, args=(name, fn), daemon=True,
                                 name=f"hotkey-{name}").start()
        except Exception:
            log.exception("the shortcut loop stopped; shortcuts are no longer available")
        finally:
            for i in handlers:
                try:
                    u32.UnregisterHotKey(None, i)
                except Exception:
                    pass


def _guarded(name: str, fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception:
        log.exception("the %s shortcut failed", name)


HOTKEYS = Hotkeys()
