"""Drawing on the screen, so Atlas can point at something instead of describing where it is.

"It's the third icon along the top, under the File menu" is a sentence he then has to decode
against what he is actually looking at. A ring drawn around the icon is not. This is a
transparent window stretched across every monitor that Atlas can put marks on: a pulsing ring
with a label, or a box around a region.

The window is click-through at the OS level, so it can sit over whatever he is working in
without ever swallowing a click -- it is an annotation on the screen, not something to interact
with. Marks expire on their own, because an overlay still up after the explanation is over is
just something in the way.

On Windows this is Tkinter, for the same reason as the badge: it ships with Python, and it owns a
thread with its own event loop. macOS only lets a process's main thread own windows, and the tool
server's main thread is busy serving, so there the overlay is a native AppKit window in a small
child process fed over stdin (pointer_mac.py). If anything about it fails -- no display, a
stripped-down Python, no transparency -- it disables itself and Atlas points with words instead.

The window is also hidden from screen capture, so Atlas's own screenshots (and guide mode's
"has the screen changed" check) see his screen, not the rings drawn over it.
"""
from __future__ import annotations
import ctypes
import json
import logging
import math
import queue
import subprocess
import sys
import threading
import time

from .config import ROOT, ensure_dpi_aware

log = logging.getLogger("atlas.pointer")

MAX_MARKS = 6               # more than this on screen at once is clutter, not guidance
MAX_SECONDS = 120.0
DEFAULT_SECONDS = 12.0
KEY = "#010b0a"             # the transparency key: every pixel left this colour is see-through
PLATE = "#04100e"           # label background: near-black, but deliberately NOT the key
COLOURS = {"teal": "#1ee3c1", "blue": "#22c9ff", "amber": "#ffb347", "red": "#ff5f6d"}
IS_MAC = sys.platform == "darwin"


class Pointer:
    """Owns a click-through Tk window on its own thread. Every method is safe from anywhere."""

    def __init__(self) -> None:
        self._q: queue.Queue[tuple[str, dict]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._marks: list[dict] = []
        self._root = None
        self._canvas = None
        self._failed = False
        self._ready = threading.Event()
        self._visible = False
        self._phase = 0.0
        self._last_frame = 0.0
        self._origin = (0, 0)
        self._size = (0, 0)

    # ------------------------------------------------------------------ public
    @property
    def available(self) -> bool:
        return not self._failed

    def start(self) -> None:
        if self._thread or self._failed:
            return
        target = self._run_child if IS_MAC else self._run
        self._thread = threading.Thread(target=target, daemon=True, name="pointer")
        self._thread.start()

    def point(self, x: int, y: int, label: str = "", seconds: float = DEFAULT_SECONDS,
              colour: str = "teal") -> bool:
        """Ring the desktop point (x, y) and label it. Desktop coordinates, not screenshot pixels."""
        return self._add({"kind": "point", "x": int(x), "y": int(y), "label": str(label)[:60],
                          "colour": COLOURS.get(colour, COLOURS["teal"]),
                          "until": time.time() + _clamp(seconds)})

    def box(self, x: int, y: int, width: int, height: int, label: str = "",
            seconds: float = DEFAULT_SECONDS, colour: str = "teal") -> bool:
        """Draw a box round a region, for something larger than a single control."""
        return self._add({"kind": "box", "x": int(x), "y": int(y),
                          "w": max(8, int(width)), "h": max(8, int(height)),
                          "label": str(label)[:60], "colour": COLOURS.get(colour, COLOURS["teal"]),
                          "until": time.time() + _clamp(seconds)})

    def clear(self) -> None:
        if not self._failed:
            self._q.put(("clear", {}))

    def showing(self) -> int:
        now = time.time()
        return sum(1 for m in self._marks if m["until"] > now)

    # ------------------------------------------------------------------ internals
    def _add(self, mark: dict) -> bool:
        if self._failed:
            return False
        self.start()
        # The first call builds the window: wait for it, so a window that fails isn't reported as drawn.
        for _ in range(100):
            if self._ready.is_set() or not self._thread.is_alive():
                break
            time.sleep(0.05)
        if self._failed:
            return False
        self._q.put(("add", mark))
        return True

    def _run_child(self) -> None:
        """macOS: run the overlay process and forward every command to it, restarting it if it dies."""
        proc = _spawn_overlay()
        if not proc:
            self._failed = True
            return
        self._ready.set()
        while True:
            line = json.dumps(list(self._q.get())) + "\n"
            for _ in range(2):
                if proc.poll() is not None:
                    # It died (killed, crashed): start a fresh one so this mark still gets drawn.
                    log.warning("pointing overlay exited; starting a new one")
                    proc = _spawn_overlay()
                    if not proc:
                        self._failed = True
                        return
                try:
                    proc.stdin.write(line)
                    proc.stdin.flush()
                    break
                except OSError:
                    proc.kill()
                    proc.wait()

    def _run(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            log.info("no tkinter: Atlas cannot point at things on screen")
            self._failed = True
            return
        # Same reason as the badge: without DPI awareness Tk sees logically-scaled coordinates,
        # so a mark drawn at a real desktop pixel lands somewhere else entirely.
        ensure_dpi_aware()
        try:
            self._root = tk.Tk()
            self._root.report_callback_exception = lambda exc, val, tb: log.exception(
                "pointer callback failed", exc_info=(exc, val, tb))
            self._root.withdraw()
            self._root.overrideredirect(True)
            self._root.attributes("-topmost", True)
            try:
                self._root.attributes("-transparentcolor", KEY)
            except Exception:
                # Without colour-key transparency this would be an opaque sheet over the whole
                # desktop, which is very much worse than not pointing at all.
                log.info("no colour-key transparency here: pointing is disabled")
                self._failed = True
                return
            left, top, w, h = _virtual_bounds()
            self._origin, self._size = (left, top), (w, h)
            self._root.geometry("%dx%d+%d+%d" % (w, h, left, top))
            self._canvas = tk.Canvas(self._root, width=w, height=h, bg=KEY,
                                     highlightthickness=0, bd=0)
            self._canvas.pack()
            self._root.update_idletasks()
            self._make_click_through()
            self._root.after(16, self._tick)
            self._ready.set()
            self._root.mainloop()
        except Exception:
            log.exception("screen pointing failed; carrying on without it")
            self._failed = True

    def _make_click_through(self) -> None:
        """Let every click pass straight through to whatever is underneath.

        The colour key already makes keyed pixels click-through, but the drawn marks themselves
        would still be solid -- so a ring round a button would block the click on the very button
        it is pointing at. WS_EX_TRANSPARENT makes the whole window ignore the mouse, and
        NOACTIVATE stops it ever taking focus from the window he is actually working in.
        """
        try:
            GA_ROOT, GWL_EXSTYLE = 2, -20
            WS_EX_TRANSPARENT, WS_EX_LAYERED = 0x00000020, 0x00080000
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080
            u32 = ctypes.windll.user32
            hwnd = u32.GetAncestor(self._root.winfo_id(), GA_ROOT)
            style = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_TRANSPARENT | WS_EX_LAYERED
                               | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            u32.SetWindowDisplayAffinity(hwnd, 0x11)        # WDA_EXCLUDEFROMCAPTURE
        except Exception:
            log.debug("could not make the pointing layer click-through", exc_info=True)

    def _tick(self) -> None:
        try:
            while True:
                cmd, arg = self._q.get_nowait()
                if cmd == "add":
                    self._marks = [m for m in self._marks if m["until"] > time.time()]
                    self._marks = self._marks[-(MAX_MARKS - 1):] + [arg]
                elif cmd == "clear":
                    self._marks = []
        except queue.Empty:
            pass

        now = time.time()
        self._marks = [m for m in self._marks if m["until"] > now]
        if self._marks and not self._visible:
            # The desktop can have changed shape since the window was sized -- a monitor plugged
            # in, or unplugged -- and a stale size would put every mark in the wrong place.
            self._resize_if_needed()
            self._root.deiconify()
            self._root.attributes("-topmost", True)
            self._visible = True
        elif not self._marks and self._visible:
            self._canvas.delete("all")
            self._root.withdraw()
            self._visible = False

        if self._visible:
            dt = min(now - (self._last_frame or now), 0.1)
            self._last_frame = now
            self._phase += dt * 3.0
            self._draw(now)
        self._root.after(16, self._tick)

    def _resize_if_needed(self) -> None:
        left, top, w, h = _virtual_bounds()
        if (left, top) == self._origin and (w, h) == self._size:
            return
        log.info("desktop changed shape; re-fitting the pointing layer")
        self._origin, self._size = (left, top), (w, h)
        self._root.geometry("%dx%d+%d+%d" % (w, h, left, top))
        self._canvas.config(width=w, height=h)

    def _draw(self, now: float) -> None:
        c = self._canvas
        c.delete("all")
        ox, oy = self._origin
        pulse = 0.5 + 0.5 * math.sin(self._phase)
        for m in self._marks:
            # A mark's last second is drawn with a draining bar under its label, so it reads as
            # finishing rather than disappearing mid-sentence.
            going = max(0.0, min(1.0, m["until"] - now))
            if m["kind"] == "point":
                self._draw_point(c, m["x"] - ox, m["y"] - oy, m, pulse, going)
            else:
                self._draw_box(c, m["x"] - ox, m["y"] - oy, m, pulse, going)

    def _draw_point(self, c, x: int, y: int, m: dict, pulse: float, going: float) -> None:
        col = m["colour"]
        # Three rings at different radii, the outer one breathing: easy to catch in peripheral
        # vision, while leaving whatever is underneath perfectly readable. Sized for a laptop
        # panel at full resolution, where a 40-pixel ring is a dot he has to go looking for.
        for i, base in enumerate((22, 38, 58)):
            r = base + (pulse * 7 if i == 2 else 0)
            c.create_oval(x - r, y - r, x + r, y + r, outline=col, width=(4, 2, 2)[i])
        # Crosshair ticks, so the exact spot is unambiguous when controls sit close together.
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            c.create_line(x + dx * 68, y + dy * 68, x + dx * 84, y + dy * 84, fill=col, width=3)
        if m["label"]:
            self._chip(c, x, y - 92, m["label"], col, going)

    def _draw_box(self, c, x: int, y: int, m: dict, pulse: float, going: float) -> None:
        col, w, h = m["colour"], m["w"], m["h"]
        c.create_rectangle(x, y, x + w, y + h, outline=col, width=2)
        # Corner brackets. The thin rectangle alone disappears against a busy window; these don't.
        arm = max(10, min(w, h) // 6)
        for cx, cy, sx, sy in ((x, y, 1, 1), (x + w, y, -1, 1),
                               (x, y + h, 1, -1), (x + w, y + h, -1, -1)):
            c.create_line(cx, cy, cx + sx * arm, cy, fill=col, width=4)
            c.create_line(cx, cy, cx, cy + sy * arm, fill=col, width=4)
        if m["label"]:
            self._chip(c, x + w / 2, y - 18, m["label"], col, going)

    def _chip(self, c, x: float, y: float, text: str, colour: str, going: float) -> None:
        """A label beside the mark, nudged to stay on the desktop rather than half off the edge."""
        vw, vh = self._size
        cw, ch = 9.6 * len(text) + 26, 19
        x = min(max(x, cw / 2 + 6), max(cw / 2 + 6, vw - cw / 2 - 6))
        y = min(max(y, ch + 4), max(ch + 4, vh - ch - 4))
        # A filled plate, because thin text over a light window is unreadable.
        c.create_rectangle(x - cw / 2, y - ch, x + cw / 2, y + ch,
                           fill=PLATE, outline=colour, width=2)
        c.create_text(x, y - 2, text=text, fill=colour, font=("Segoe UI", 13, "bold"))
        if going < 1.0:
            c.create_rectangle(x - cw / 2, y + ch - 4, x - cw / 2 + cw * going, y + ch,
                               fill=colour, outline=colour)


def _spawn_overlay():
    """Start the macOS overlay process (pointer_mac.py); None if it does not come up."""
    try:
        proc = subprocess.Popen([sys.executable, "-m", "atlas.pointer_mac"], cwd=str(ROOT),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        if proc.stdout.readline().strip() == "ready":
            return proc
        proc.kill()
    except Exception:
        log.exception("could not start the pointing overlay")
    log.info("the pointing overlay did not start: pointing is disabled")
    return None


def _clamp(seconds: float) -> float:
    try:
        return max(1.0, min(float(seconds), MAX_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_SECONDS


def _virtual_bounds() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the whole desktop, every monitor included."""
    try:
        u = ctypes.windll.user32
        w, h = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
        if w and h:
            return u.GetSystemMetrics(76), u.GetSystemMetrics(77), w, h
    except Exception:
        log.debug("no win32 virtual bounds", exc_info=True)
    from .integrations import desktop
    v = desktop.virtual_screen()
    return v["left"], v["top"], v["width"], v["height"]


POINTER = Pointer()
