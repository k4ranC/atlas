"""A small always-on-top badge, so you can tell he is listening when the HUD is not on screen.

The HUD answers "is he listening?" perfectly well when you can see it, and not at all when you are
in another app full-screen -- which is most of the time. This puts a pulsing dot in the corner for
the few seconds a turn lasts, and takes it away again.

Tkinter is used because it ships with Python: no extra dependency for something this small. It
insists on owning a thread with its own event loop, so the whole thing lives on one daemon thread
and the rest of Atlas talks to it by setting a flag. If anything about it fails -- a machine with
no display, a stripped-down Python -- it disables itself and Atlas carries on without it.
"""
from __future__ import annotations
import ctypes
import json
import logging
import queue
import threading
import time

from .config import CONFIG, IS_MAC, LOCAL_DATA, ensure_dpi_aware

log = logging.getLogger("atlas.overlay")
POS_FILE = LOCAL_DATA / "overlay_pos.json"       # this screen's own layout -- never shared, see config.py

# state -> (label, colour). Only the states worth interrupting the screen for.
LOOK = {
    "listening": ("listening", "#1ee3c1"),
    "transcribing": ("thinking", "#22c9ff"),
    "thinking": ("thinking", "#22c9ff"),
    "working": ("working", "#22c9ff"),
    "speaking": ("speaking", "#1ee3c1"),
}

# The core disc's fill. Near-black so it reads as the orb's centre, but deliberately a different
# value from the window's transparency key, because keyed pixels are click-through and this disc
# is the part you grab to move the badge.
CORE_FILL = "#04100e"


class Overlay:
    """Owns a Tk window on its own thread. show()/hide() are safe from anywhere."""

    def __init__(self) -> None:
        cfg = CONFIG.get("overlay", {}) or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.corner = str(cfg.get("corner", "bottom-right"))
        self.size = int(cfg.get("size", 132))
        self.margin = int(cfg.get("margin", 28))
        self.opacity = float(cfg.get("opacity", 0.92))
        self.min_visible = float(cfg.get("min_visible_seconds", 1.5))
        self._q: queue.Queue[tuple[str, str]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._visible = False
        self._state = "listening"
        self._phase = 0.0
        self._last_frame = 0.0
        self._shown_at = 0.0
        self._hide_requested = False
        self._root = None
        self._canvas = None
        self._failed = False
        self._drag = None
        self._dragged = False
        self._click_pending = None

    # ------------------------------------------------------------------ public
    def start(self) -> None:
        if not self.enabled or self._thread or self._failed:
            return
        if IS_MAC:
            # AppKit aborts the whole process (uncatchable) if Tk makes a window off the main thread.
            log.info("the on-screen badge needs the main thread on macOS; disabled here")
            self._failed = True
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="overlay")
        self._thread.start()

    def show(self, state: str = "listening") -> None:
        """Put the badge on screen (or update what it says). Ignored when disabled."""
        if self.enabled and not self._failed:
            self._q.put(("show", state))

    def hide(self) -> None:
        if self.enabled and not self._failed:
            self._q.put(("hide", ""))

    def on_state(self, state: str) -> None:
        """Follow Atlas's state: visible while something is happening, gone when idle."""
        if state in LOOK:
            self.show(state)
        else:
            self.hide()

    # ------------------------------------------------------------------ the thread
    def _run(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            log.info("no tkinter: the on-screen badge is disabled")
            self._failed = True
            return
        # Without DPI awareness, Windows silently scales the coordinates Tk sees (window geometry
        # and mouse events alike), so they stop lining up with the real pixel bounds
        # GetSystemMetrics reports -- the drag then hits an invisible wall well short of the real
        # screen edge. Normally main() has already done this; this covers the badge being started
        # on its own, and is a no-op the second time.
        ensure_dpi_aware()
        try:
            self._root = tk.Tk()
            # Tk callback exceptions (e.g. inside the drag handlers) are swallowed by default
            # instead of reaching our own logger, which makes them invisible in the log.
            self._root.report_callback_exception = lambda exc, val, tb: log.exception(
                "overlay callback failed", exc_info=(exc, val, tb))
            self._root.withdraw()
            self._root.overrideredirect(True)          # no title bar, no taskbar entry
            self._root.attributes("-topmost", True)
            # Colour-key transparency, so the badge floats instead of sitting in a dark square.
            # Deliberately not also setting "-alpha" here: Windows applies a layered window's
            # colour-key and its alpha through the same mechanism, and setting both on one
            # Toplevel is known to make the keyed (meant to be see-through) pixels render as a
            # solid white block instead of transparent, rather than blending the two.
            # The catch is that keyed pixels are click-through at the OS level, which is why this
            # was dropped before: with only thin rings drawn, there was almost nothing left to
            # grab. _draw now fills the core disc in a colour that is deliberately NOT the key, so
            # the middle of the badge is solid, visible and draggable while everything around it
            # is genuinely see-through.
            bg = "#010b0a"
            try:
                self._root.attributes("-transparentcolor", bg)
            except Exception:
                log.debug("no colour-key transparency on this platform", exc_info=True)
            self._canvas = tk.Canvas(self._root, width=self.size, height=self.size,
                                     bg=bg, highlightthickness=0, bd=0)
            self._canvas.pack()
            self._place()
            # Clicking it brings the full HUD up; dragging it moves the badge instead, and the
            # new spot sticks between restarts. Distinguished by whether the pointer actually moved.
            self._canvas.bind("<ButtonPress-1>", self._on_press)
            self._canvas.bind("<B1-Motion>", self._on_drag)
            self._canvas.bind("<ButtonRelease-1>", self._on_release)
            self._root.update_idletasks()
            self._prevent_focus_steal()
            self._root.after(40, self._tick)
            self._root.mainloop()
        except Exception:
            log.exception("on-screen badge failed; carrying on without it")
            self._failed = True

    def _prevent_focus_steal(self) -> None:
        """Stop the badge from ever becoming the foreground window.

        It is -topmost so it stays visible over whatever else is on screen, but topmost is not
        the same as focused. Without this, deiconify()/attributes("-topmost", ...) can hand it
        Windows' input focus, so clicks and keystrokes meant for the real window underneath pile
        up on this tiny badge instead -- everything behind it stops responding to the mouse and
        keyboard until the badge is dismissed.
        """
        try:
            GA_ROOT, GWL_EXSTYLE = 2, -20
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080
            u32 = ctypes.windll.user32
            hwnd = u32.GetAncestor(self._root.winfo_id(), GA_ROOT)
            style = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        except Exception:
            log.debug("could not mark the badge non-activating", exc_info=True)

    def _place(self) -> None:
        s = self.size
        saved = self._load_pos()
        if saved and self._on_screen(*saved):
            self._root.geometry(f"{s}x{s}+{saved[0]}+{saved[1]}")
            return
        if saved:
            # The spot it was left in belongs to a monitor that is no longer there -- park it at
            # x=-1886 on a second screen, unplug, and the badge is drawn off the side of the world
            # every launch after. Nothing errors; he simply never sees it listening again.
            log.info("saved badge position %s is off the current desktop; returning it to the %s", saved, self.corner)
            try:
                POS_FILE.unlink(missing_ok=True)
            except Exception:
                log.debug("could not clear the stale badge position", exc_info=True)
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        m = self.margin
        pos = {"bottom-right": (sw - s - m, sh - s - m - 40),
               "bottom-left": (m, sh - s - m - 40),
               "top-right": (sw - s - m, m),
               "top-left": (m, m)}.get(self.corner, (sw - s - m, sh - s - m - 40))
        self._root.geometry(f"{s}x{s}+{pos[0]}+{pos[1]}")

    def _on_screen(self, x: int, y: int) -> bool:
        """Whether a badge placed here would actually be visible on the monitors attached now.

        A corner touching the desktop is not enough to find it by eye, so most of the badge has
        to land inside the visible area for the position to be worth restoring.
        """
        left, top, right, bottom = self._virtual_bounds()
        need = self.size * 0.6
        return (x + self.size - left >= need and right - x >= need
                and y + self.size - top >= need and bottom - y >= need)

    def _load_pos(self) -> tuple[int, int] | None:
        try:
            d = json.loads(POS_FILE.read_text(encoding="utf-8"))
            return int(d["x"]), int(d["y"])
        except Exception:
            return None

    def _save_pos(self) -> None:
        try:
            POS_FILE.write_text(json.dumps({"x": self._root.winfo_x(), "y": self._root.winfo_y()}), encoding="utf-8")
        except Exception:
            log.debug("could not save the badge position", exc_info=True)

    def _on_press(self, e) -> None:
        if self._click_pending is not None:
            # Windows' touchpad "tap and drag" sends a quick tap-release before the real press
            # that does the dragging -- this is that second press, continuing the same gesture,
            # not a fresh click. Cancel the pending "it was just a click" decision.
            self._root.after_cancel(self._click_pending)
            self._click_pending = None
        else:
            self._dragged = False
        self._drag = (e.x_root, e.y_root, self._root.winfo_x(), self._root.winfo_y())

    def _on_drag(self, e) -> None:
        if not self._drag:
            return
        x0, y0, wx, wy = self._drag
        dx, dy = e.x_root - x0, e.y_root - y0
        if abs(dx) > 3 or abs(dy) > 3:
            self._dragged = True
        left, top, right, bottom = self._virtual_bounds()
        nx = min(max(wx + dx, left), right - self.size)
        ny = min(max(wy + dy, top), bottom - self.size)
        self._root.geometry(f"+{nx}+{ny}")

    def _virtual_bounds(self) -> tuple[int, int, int, int]:
        """(left, top, right, bottom) of the whole desktop, spanning every monitor -- not just
        the primary one winfo_screenwidth/height reports, so dragging onto a second screen
        (including one placed above the primary, at negative Y) is not silently clamped away."""
        try:
            u = ctypes.windll.user32
            left, top = u.GetSystemMetrics(76), u.GetSystemMetrics(77)      # SM_XVIRTUALSCREEN/Y
            w, h = u.GetSystemMetrics(78), u.GetSystemMetrics(79)           # SM_CXVIRTUALSCREEN/Y
            return left, top, left + w, top + h
        except Exception:
            return 0, 0, self._root.winfo_screenwidth(), self._root.winfo_screenheight()

    def _on_release(self, _e) -> None:
        if self._dragged:
            self._save_pos()
            self._drag = None
            return
        # Not a drag yet, but don't open the HUD immediately: give a beat for a "tap and drag"
        # gesture's second press to arrive before deciding this really was just a click.
        self._click_pending = self._root.after(220, self._confirm_click)

    def _confirm_click(self) -> None:
        self._click_pending = None
        self._drag = None
        self._open_hud()

    def _open_hud(self) -> None:
        try:
            import webbrowser
            webbrowser.open(f"http://localhost:{CONFIG['server']['port']}")
        except Exception:
            log.debug("could not open the HUD from the badge", exc_info=True)

    def _tick(self) -> None:
        """One animation frame, and whatever show/hide arrived since the last one.

        A hide is not acted on right away: a wake word that catches nothing reverts to idle
        almost instantly, and without a floor the badge would flash for a frame or two and be
        gone before it registered at all. It stays up min_visible seconds from when it first
        appeared, then actually withdraws once that has elapsed.
        """
        try:
            while True:
                cmd, arg = self._q.get_nowait()
                if cmd == "show":
                    self._state = arg
                    self._hide_requested = False
                    if not self._visible:
                        self._root.deiconify()
                        self._root.attributes("-topmost", True)
                        self._visible = True
                        self._shown_at = time.time()
                elif cmd == "hide" and self._visible:
                    self._hide_requested = True
        except queue.Empty:
            pass
        if self._visible and self._hide_requested and time.time() - self._shown_at >= self.min_visible:
            self._root.withdraw()
            self._visible = False
            self._hide_requested = False
        elif self._visible:
            # Advance by elapsed time rather than a fixed step per frame. Tk's after() is only
            # approximate and drifts under load, so a fixed step made the badge speed up and slow
            # down; this keeps one pace whatever the scheduler actually manages.
            now = time.time()
            dt = min(now - (self._last_frame or now), 0.1)
            self._last_frame = now
            self._phase += dt * 3.1
            self._draw()
        self._root.after(16, self._tick)          # ~60fps: 40ms was visibly steppy

    def _draw(self) -> None:
        """A miniature of the HUD orb: rings, a soft core, and the waveform through the middle.

        Deliberately the same shape as the thing on screen, so the badge reads as Atlas at a
        glance rather than as a generic notification dot. Tk has no per-item alpha, so depth comes
        from line width and radius instead of opacity.
        """
        import math
        c = self._canvas
        c.delete("all")
        label, colour = LOOK.get(self._state, LOOK["listening"])
        mid = self.size / 2
        pulse = 0.5 + 0.5 * math.sin(self._phase)

        # Outer tick ring, like the orb's dial.
        r_tick = mid - 5
        for i in range(36):
            a = (i / 36) * math.tau
            long = i % 3 == 0
            inner = r_tick - (6 if long else 3)
            c.create_line(mid + math.cos(a) * inner, mid + math.sin(a) * inner,
                          mid + math.cos(a) * r_tick, mid + math.sin(a) * r_tick,
                          fill=colour, width=1)

        # Two rotating broken arcs.
        for k in range(2):
            r = mid - 14 - k * 9
            span = 70 + 40 * math.sin(self._phase * 0.7 + k)
            start = math.degrees(self._phase * (0.8 + k * 0.5)) * (1 if k == 0 else -1)
            for seg in range(3):
                c.create_arc(mid - r, mid - r, mid + r, mid + r,
                             start=start + seg * 120, extent=span / 3,
                             style="arc", outline=colour, width=2 if k == 0 else 1)

        # Core circle, breathing. Filled, and filled in a colour that is deliberately not the
        # window's transparency key: keyed pixels are click-through, so this disc is what stays
        # solid enough to grab and drag the badge by. It also reads as the HUD orb's dark centre.
        core = mid - 34 + pulse * 2
        c.create_oval(mid - core, mid - core, mid + core, mid + core,
                      fill=CORE_FILL, outline=colour, width=2)

        # The waveform: the orb's signature, an enveloped sine that moves while he is active.
        pts = []
        half = core - 4
        amp = (2 if self._state == "listening" else 5) + pulse * 4
        for x in range(int(-half), int(half) + 1, 2):
            env = math.exp(-(x * x) / (half * half * 0.42))
            y = (math.sin(x * 0.30 + self._phase * 2.2) * amp
                 + math.sin(x * 0.61 - self._phase * 2.9) * amp * 0.4) * env
            pts += [mid + x, mid + y]
        if len(pts) >= 4:
            c.create_line(*pts, fill=colour, width=2, smooth=True)

        c.create_text(mid, self.size - 9, text=label.upper(), fill=colour,
                      font=("Segoe UI", 7, "bold"))

OVERLAY = Overlay()
