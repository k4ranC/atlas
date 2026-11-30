"""The macOS pointing overlay, run as its own process by pointer.py (`python -m atlas.pointer_mac`).

Native AppKit, not Tk: Tk's "transparent" window on macOS painted a solid black sheet over the
whole screen. These are borderless, clear, click-through windows that are only on screen while there
is a mark to show, so even if drawing ever went wrong they could not stay in his way.

One window per display: macOS keeps a window on a single display, so one window stretched across
two was cut down to the first, and a box on the second monitor fell outside it entirely.

Commands arrive as JSON lines on stdin, the same ["add", mark] / ["clear", {}] pointer.py queues.
"""
from __future__ import annotations
import json
import math
import os
import queue
import sys
import threading
import time

from AppKit import (NSApplication, NSBackingStoreBuffered, NSBezierPath, NSColor, NSFont,
                    NSFontAttributeName, NSForegroundColorAttributeName, NSScreen, NSString,
                    NSTimer, NSView, NSWindow)

from .pointer import MAX_MARKS, PLATE

Q: queue.Queue = queue.Queue()
MARKS: list[dict] = []


def _colour(hexs: str, alpha: float = 1.0):
    r, g, b = (int(hexs[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, alpha)


def _line(x1, y1, x2, y2, width):
    p = NSBezierPath.bezierPath()
    p.moveToPoint_((x1, y1))
    p.lineToPoint_((x2, y2))
    p.setLineWidth_(width)
    p.stroke()


class Layer(NSView):
    def isFlipped(self):
        return True                          # y grows downwards, like the desktop coordinates marks use

    def drawRect_(self, rect):
        NSColor.clearColor().set()
        NSBezierPath.fillRect_(rect)
        now = time.time()
        pulse = 0.5 + 0.5 * math.sin(now * 3.0)
        vw, vh = self.frame().size
        for m in MARKS:
            going = max(0.0, min(1.0, m["until"] - now))
            x, y = m["x"] - self.desk[0], m["y"] - self.desk[1]     # into this display's own coordinates
            w, h = (m["w"], m["h"]) if m["kind"] == "box" else (0, 0)
            if x + w < -100 or x > vw + 100 or y + h < -100 or y > vh + 100:
                continue                                           # on another display
            col = _colour(m["colour"])
            col.set()
            if m["kind"] == "point":
                for i, base in enumerate((22, 38, 58)):
                    r = base + (pulse * 7 if i == 2 else 0)
                    p = NSBezierPath.bezierPathWithOvalInRect_(((x - r, y - r), (2 * r, 2 * r)))
                    p.setLineWidth_((4, 2, 2)[i])
                    p.stroke()
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    _line(x + dx * 68, y + dy * 68, x + dx * 84, y + dy * 84, 3)
                chip_at = (x, y - 92)
            else:
                p = NSBezierPath.bezierPathWithRect_(((x, y), (w, h)))
                p.setLineWidth_(2)
                p.stroke()
                arm = max(10, min(w, h) // 6)
                for cx, cy, sx, sy in ((x, y, 1, 1), (x + w, y, -1, 1), (x, y + h, 1, -1), (x + w, y + h, -1, -1)):
                    _line(cx, cy, cx + sx * arm, cy, 4)
                    _line(cx, cy, cx, cy + sy * arm, 4)
                chip_at = (x + w / 2, y - 18)
            # The label belongs to the display holding the mark's centre, or it would be pinned to
            # the edge of every other one.
            if m["label"] and 0 <= x + w / 2 < vw and 0 <= y + h / 2 < vh:
                _chip((vw, vh), chip_at, m["label"], m["colour"], going)


def _chip(size, at, text, hexs, going) -> None:
    """A label beside the mark, kept on screen. (Not a Layer method: PyObjC would treat it as a selector.)"""
    attrs = {NSFontAttributeName: NSFont.boldSystemFontOfSize_(13),
             NSForegroundColorAttributeName: _colour(hexs)}
    s = NSString.stringWithString_(text)
    tw, th = s.sizeWithAttributes_(attrs)
    vw, vh = size
    cw, ch = tw + 26, th + 12
    x = min(max(at[0] - cw / 2, 6), max(6, vw - cw - 6))
    y = min(max(at[1] - ch / 2, 4), max(4, vh - ch - 4))
    _colour(PLATE).set()
    NSBezierPath.fillRect_(((x, y), (cw, ch)))
    _colour(hexs).set()
    p = NSBezierPath.bezierPathWithRect_(((x, y), (cw, ch)))
    p.setLineWidth_(2)
    p.stroke()
    s.drawAtPoint_withAttributes_((x + 13, y + 6), attrs)
    if going < 1.0:
        NSBezierPath.fillRect_(((x, y + ch - 4), (cw * going, 4)))


def _displays() -> list[tuple[float, float, float, float]]:
    """Each display as (left, top, width, height) in desktop points: y down from the main display's top."""
    screens = [sc.frame() for sc in NSScreen.screens()]
    main_h = screens[0].size.height
    return [(f.origin.x, main_h - (f.origin.y + f.size.height), f.size.width, f.size.height) for f in screens]


def _windows() -> list:
    main_h = NSScreen.screens()[0].frame().size.height
    out = []
    for left, top, w, h in _displays():
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((left, main_h - top - h), (w, h)), 0, NSBackingStoreBuffered, False)
        win.setReleasedWhenClosed_(False)
        win.setOpaque_(False)
        win.setBackgroundColor_(NSColor.clearColor())
        win.setHasShadow_(False)
        win.setIgnoresMouseEvents_(True)
        win.setLevel_(1000)                      # screen-saver level: above the menu bar
        win.setCollectionBehavior_(1 | 16 | 256) # all Spaces, stationary, over full-screen apps
        if not os.environ.get("ATLAS_POINTER_CAPTURABLE"):
            win.setSharingType_(0)               # out of screenshots, so Atlas sees his screen, not its rings
        view = Layer.alloc().initWithFrame_(((0, 0), (w, h)))
        view.desk = (left, top)
        win.setContentView_(view)
        out.append(win)
    return out


def _read_stdin() -> None:
    for line in sys.stdin:
        try:
            Q.put(json.loads(line))
        except ValueError:
            pass
    Q.put(["quit", {}])                      # the tool server went away: so do we


def main() -> None:
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)              # accessory: no Dock icon, never the active app
    state = {"layout": _displays(), "wins": _windows()}

    def tick(_timer) -> None:
        while True:
            try:
                cmd, arg = Q.get_nowait()
            except queue.Empty:
                break
            if cmd == "add":
                MARKS[:] = [m for m in MARKS if m["until"] > time.time()][-(MAX_MARKS - 1):] + [arg]
                if _displays() != state["layout"]:      # a monitor came or went since the windows were made
                    for win in state["wins"]:
                        win.close()
                    state["layout"], state["wins"] = _displays(), _windows()
            elif cmd == "clear":
                MARKS.clear()
            elif cmd == "quit":
                os._exit(0)
        MARKS[:] = [m for m in MARKS if m["until"] > time.time()]
        for win in state["wins"]:
            if MARKS:
                if not win.isVisible():
                    win.orderFrontRegardless()   # shows it without activating this app
                win.contentView().setNeedsDisplay_(True)
            elif win.isVisible():
                win.orderOut_(None)              # nothing to show: nothing on screen at all

    NSTimer.scheduledTimerWithTimeInterval_repeats_block_(1 / 30, True, tick)
    threading.Thread(target=_read_stdin, daemon=True).start()
    print("ready", flush=True)
    app.run()


if __name__ == "__main__":
    main()
