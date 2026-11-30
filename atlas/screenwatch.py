"""Watching the screen over time, rather than glancing at it once.

see_screen answers "what is on screen"; this answers "what is it doing" -- a video playing, a
progress bar filling, a game, an animation. It samples stills over a few seconds and hands back
the paths, so the brain can open the two or three that matter instead of being given a wall of
near-identical images.
"""
from __future__ import annotations
import logging
import time
from pathlib import Path

from .config import DATA
from .integrations import desktop

log = logging.getLogger("atlas.screenwatch")

DIR = DATA / "screenwatch"
MAX_SECONDS = 60.0
MAX_SHOTS = 12
KEEP = 3            # runs kept on disk; older ones are deleted on the next run


def watch(seconds: float = 6.0, shots: int = 5, monitor: int = 0, max_width: int = 1100) -> dict:
    """Take `shots` stills evenly across `seconds`. Blocks for the whole duration."""
    seconds = max(0.5, min(float(seconds), MAX_SECONDS))
    shots = max(2, min(int(shots), MAX_SHOTS))
    _tidy()
    run = DIR / str(int(time.time()))
    run.mkdir(parents=True, exist_ok=True)

    gap = seconds / (shots - 1) if shots > 1 else 0
    started = time.time()
    out = []
    for i in range(shots):
        target = started + i * gap
        wait = target - time.time()
        if wait > 0:
            time.sleep(wait)
        at = round(time.time() - started, 2)
        try:
            png = desktop.screenshot_png(max_width, monitor)
        except Exception:
            log.exception("screen capture failed mid-watch")
            break
        f = run / f"t{at:06.2f}s.png".replace(" ", "0")
        f.write_bytes(png)
        out.append({"at_seconds": at, "path": str(f)})
    log.info("watched the screen for %.1fs, %d stills", time.time() - started, len(out))
    return {"watched_seconds": round(time.time() - started, 1), "count": len(out), "stills": out,
            "note": "Open the stills you need with your Read tool; they are in order."}


THUMB_WIDTH = 640       # fine enough to see a dialog open or a page change, coarse enough to be cheap
CHANGED_PIXELS = 40     # thumbnail pixels that must change: a blinking caret or the clock is fewer


def wait_for_change(seconds: float = 45.0, monitor: int = 0, poll: float = 0.5) -> bool:
    """Block until the screen changes and then holds still (he did the step and it finished
    loading), or `seconds` pass. True if it changed at all."""
    import mss
    import numpy as np
    from PIL import Image
    seconds = max(2.0, min(float(seconds), MAX_SECONDS))
    with mss.mss() as sct:
        mon = sct.monitors[monitor] if 0 <= monitor < len(sct.monitors) else sct.monitors[0]

        def thumb():
            raw = sct.grab(mon)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX").convert("L")
            return np.asarray(img.resize((THUMB_WIDTH, max(1, img.height * THUMB_WIDTH // img.width))), dtype=np.int16)

        def differs(a, b) -> bool:
            return int((np.abs(a - b) > 24).sum()) >= CHANGED_PIXELS

        base = prev = thumb()
        moved = False
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(poll)
            cur = thumb()
            if not moved:
                moved = differs(base, cur)
            elif not differs(prev, cur):
                return True
            prev = cur
    return moved


def _tidy() -> None:
    try:
        runs = sorted((d for d in DIR.iterdir() if d.is_dir()), key=lambda d: d.name)
        for old in runs[:-KEEP]:
            for f in old.iterdir():
                try:
                    f.unlink()
                except OSError:
                    pass
            old.rmdir()
    except OSError:
        pass
