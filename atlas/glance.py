"""What he is looking at this second: the cursor, the window under it, and whatever he highlighted.

`see_screen` answers "what is on the screen", which is a lot of screen. Most of the time the
question is about one small part of it -- the thing he has just selected, or the control his
cursor is resting on -- and handing the brain the whole desktop and hoping it finds the right
corner is a poor way to ask. This gathers the narrow context instead: where the pointer is, which
window and monitor that lands on, the text he has highlighted, and a crop of the screen around
the pointer at full resolution, which is far more readable than the same region inside a
downscaled full-desktop capture.

Reading the selection means borrowing the clipboard for a moment, which is the only way to get
at the highlighted text of an application that is not ours. It is cleared first so that a copy
which does nothing (because nothing was selected) is distinguishable from a real one, and the
previous contents are always put back.
"""
from __future__ import annotations
import logging
import time
from pathlib import Path

from .config import DATA
from .integrations import desktop

log = logging.getLogger("atlas.glance")

DIR = DATA / "glance"
CROP_KEEP = 8                   # crops kept on disk; older ones go on the next capture
MAX_SELECTION = 20000           # characters; past this it is a document, not a selection


def cursor() -> dict:
    """The pointer, and what it is resting on."""
    try:
        x, y = desktop.cursor_pos()
    except Exception:
        log.debug("could not read the cursor position", exc_info=True)
        return {}
    out: dict = {"x": x, "y": y}
    try:
        for m in desktop.screens():
            if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
                out["screen"] = m["number"]
                out["screen_label"] = m["label"]
                break
    except Exception:
        log.debug("could not work out which screen the cursor is on", exc_info=True)
    try:
        win = desktop.active_window() or {}
        if win.get("title"):
            out["window"] = win["title"]
        if win.get("app"):
            out["app"] = win["app"]
    except Exception:
        log.debug("could not read the active window", exc_info=True)
    return out


def selection(restore: bool = True) -> str:
    """The text he currently has highlighted, anywhere on the machine.

    There is no cross-application way to ask "what is selected", so this copies it. The clipboard
    is emptied first: without that, a copy over an empty selection leaves the old contents in
    place and they come back looking like the answer -- Atlas confidently explaining something he
    copied an hour ago. Empty afterwards therefore means nothing was selected, which is the truth.
    """
    try:
        before = desktop.get_clipboard()
    except Exception:
        before = ""
    try:
        desktop.set_clipboard("")
    except Exception:
        log.debug("could not clear the clipboard", exc_info=True)
        return ""
    got = ""
    try:
        desktop.hotkey(desktop.mod_key(), "c")
        # The copy is asynchronous: the application has to notice the keystroke and fill the
        # clipboard itself. Poll briefly rather than guessing one sleep that is either too short
        # for a slow app or wasted time for a fast one.
        deadline = time.time() + 0.6
        while time.time() < deadline:
            time.sleep(0.04)
            try:
                got = desktop.get_clipboard() or ""
            except Exception:
                got = ""
            if got:
                break
    except Exception:
        log.debug("could not copy the selection", exc_info=True)
    finally:
        if restore:
            try:
                desktop.set_clipboard(before)
            except Exception:
                log.debug("could not restore the clipboard", exc_info=True)
    got = got.strip()
    if len(got) > MAX_SELECTION:
        got = got[:MAX_SELECTION] + "\n… (truncated)"
    return got


def crop_around_cursor(radius: int = 460) -> dict:
    """A full-resolution square of screen centred on the pointer, saved as a PNG.

    Captured at native resolution rather than scaled, because the point of looking here is to
    read something small -- a label, an error, a menu item -- and that is exactly what survives
    least well in a downscaled capture of the whole desk.
    """
    pos = cursor()
    if not pos:
        return {}
    _tidy()
    DIR.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image
        import mss
        with mss.mss() as sct:
            v = sct.monitors[0]
            left = max(v["left"], pos["x"] - radius)
            top = max(v["top"], pos["y"] - radius)
            right = min(v["left"] + v["width"], pos["x"] + radius)
            bottom = min(v["top"] + v["height"], pos["y"] + radius)
            if right - left < 20 or bottom - top < 20:
                return {}
            raw = sct.grab({"left": left, "top": top, "width": right - left, "height": bottom - top})
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        f = DIR / f"cursor_{int(time.time() * 1000)}.png"
        img.save(f, format="PNG", optimize=True)
    except Exception:
        log.exception("could not crop the screen around the cursor")
        return {}
    return {"path": str(f), "left": left, "top": top, "width": right - left, "height": bottom - top,
            "cursor": {"x": pos["x"], "y": pos["y"]}}


def context(include_crop: bool = True, include_selection: bool = True) -> dict:
    """Everything narrow about this moment, for a question that starts "what is this?"."""
    out = {"cursor": cursor()}
    if include_selection:
        sel = selection()
        if sel:
            out["selected_text"] = sel
    if include_crop:
        crop = crop_around_cursor()
        if crop:
            out["around_cursor"] = crop
    return out


def _tidy() -> None:
    try:
        shots = sorted(DIR.glob("cursor_*.png"))
        for old in shots[:-CROP_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass
