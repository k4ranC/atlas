"""Desktop control on macOS: screenshots, windows, launching apps, mouse and keyboard, clipboard.

Same function names as desktop_win.py; `desktop.py` picks between them. Screens and pixels go
through mss and pyautogui exactly as on Windows, but anything to do with *windows* goes through
AppleScript, because macOS has no public API for moving another application's window and System
Events is the supported way in.

Two permissions have to be granted once, in System Settings -> Privacy & Security:
  * Screen Recording  -- without it screenshots come back as an empty desktop picture
  * Accessibility     -- without it clicks, typing and window moves are silently ignored
Both are granted to the terminal (or the app) that launched Atlas, not to Atlas itself.
"""
from __future__ import annotations
import base64
import io
import logging
import os
import shutil
import subprocess
import time
from difflib import SequenceMatcher

import pyautogui
import mss
from PIL import Image

log = logging.getLogger("atlas.desktop")
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.05

MENU_BAR_H = 25          # macOS reserves this much of the primary screen; windows cannot go under it
_OSA_TIMEOUT = 15.0


def mod_key() -> str:
    """The "do things to the app" modifier: command here, control on Windows."""
    return "command"


def _osa(script: str, timeout: float = _OSA_TIMEOUT) -> str:
    """Run AppleScript and return stdout. Errors are logged and returned empty, because every
    caller has a sensible "couldn't do it" path and none of them should raise at Atlas."""
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            log.debug("osascript failed: %s", (r.stderr or "").strip()[:200])
            return ""
        return (r.stdout or "").strip()
    except Exception:
        log.debug("osascript error", exc_info=True)
        return ""


# ------------------------------------------------------------------ screens and screenshots
def virtual_screen() -> dict:
    """Bounds of every monitor combined, plus each monitor on its own. mss numbers from 1;
    index 0 is the union, whose origin can be negative when a screen sits left of or above the main one."""
    with mss.mss() as sct:
        v = sct.monitors[0]
        mons = [{"index": i, "left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]}
                for i, m in enumerate(sct.monitors[1:], start=1)]
    return {"left": v["left"], "top": v["top"], "width": v["width"], "height": v["height"],
            "count": len(mons), "monitors": mons}


def screenshot_png(max_width: int = 1600, monitor: int = 0) -> bytes:
    """monitor=0 captures every screen side by side; 1, 2, ... capture just that one."""
    with mss.mss() as sct:
        mon = sct.monitors[monitor] if 0 <= monitor < len(sct.monitors) else sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    if img.width > max_width:
        img = img.resize((max_width, int(img.height * max_width / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def shot_geometry(max_width: int = 1600, monitor: int = 0) -> dict:
    """What a screenshot at these settings covers, so its pixels can be turned back into clicks.

    On a Retina display mss returns physical pixels while the mouse works in points, so the
    scale here is the ratio of the two and to_screen() stays correct either way.
    """
    with mss.mss() as sct:
        mon = sct.monitors[monitor] if 0 <= monitor < len(sct.monitors) else sct.monitors[0]
        left, top, w, h = mon["left"], mon["top"], mon["width"], mon["height"]
    shot_w = min(w, max_width)
    scale = w / shot_w if shot_w else 1.0
    return {"left": left, "top": top, "width": w, "height": h,
            "shot_width": shot_w, "shot_height": int(round(h / scale)), "scale": scale}


def to_screen(x: float, y: float, max_width: int = 1600, monitor: int = 0) -> tuple[int, int]:
    """Screenshot pixel -> real desktop coordinate, accounting for scaling and monitor offset."""
    g = shot_geometry(max_width, monitor)
    return int(round(g["left"] + x * g["scale"])), int(round(g["top"] + y * g["scale"]))


def screenshot_b64(max_width: int = 1600) -> str:
    return base64.b64encode(screenshot_png(max_width)).decode()


def screen_size() -> tuple[int, int]:
    """Primary monitor only. For the whole desk use virtual_screen()."""
    return pyautogui.size()


def screens() -> list[dict]:
    """Every monitor with a stable, human number: screen 1 is the primary (the built-in panel),
    the rest numbered by position. Also says where each sits relative to the primary, so
    "the top screen" / "the left screen" resolve."""
    with mss.mss() as sct:
        raw = [dict(m) for m in sct.monitors[1:]]
    mons = []
    for i, m in enumerate(raw, start=1):
        primary = m["left"] == 0 and m["top"] == 0        # macOS puts the main display's origin at 0,0
        work = {"left": m["left"], "top": m["top"] + (MENU_BAR_H if primary else 0),
                "width": m["width"], "height": m["height"] - (MENU_BAR_H if primary else 0)}
        mons.append({"device": f"display {i}", "primary": primary, "left": m["left"], "top": m["top"],
                     "width": m["width"], "height": m["height"], "work": work, "mss_index": i})
    if not mons:
        return []
    prim = next((m for m in mons if m["primary"]), mons[0])
    others = sorted((m for m in mons if m is not prim), key=lambda m: (m["left"], m["top"]))
    ordered = [prim] + others
    for n, m in enumerate(ordered, start=1):
        m["number"] = n
        cx, cy = m["left"] + m["width"] / 2, m["top"] + m["height"] / 2
        pcx, pcy = prim["left"] + prim["width"] / 2, prim["top"] + prim["height"] / 2
        if m is prim:
            pos = "primary (built-in display)"
        elif abs(cy - pcy) > abs(cx - pcx):
            pos = "above the primary" if cy < pcy else "below the primary"
        else:
            pos = "left of the primary" if cx < pcx else "right of the primary"
        m["position"] = pos
        m["label"] = f"screen {n}: {m['width']}x{m['height']}, {pos}"
    return ordered


def resolve_screen(which) -> dict | None:
    """Accepts 1/2/…, 'primary', 'laptop', 'external', 'top', 'left', 'right', 'bottom', 'big', 'small'."""
    scr = screens()
    if which is None or which == "" or which == 0 or not scr:
        return None
    if isinstance(which, int) or str(which).strip().isdigit():
        n = int(which)
        return next((m for m in scr if m["number"] == n), None)
    w = str(which).lower()
    if any(k in w for k in ("primary", "laptop", "main", "built-in", "builtin")):
        return scr[0]
    if any(k in w for k in ("external", "second", "other", "monitor")) and len(scr) > 1:
        return scr[1]
    for m in scr:
        if any(k in w for k in ("top", "above")) and "above" in m["position"]: return m
        if any(k in w for k in ("bottom", "below")) and "below" in m["position"]: return m
        if "left" in w and "left" in m["position"]: return m
        if "right" in w and "right" in m["position"]: return m
    if "big" in w or "large" in w:
        return max(scr, key=lambda m: m["width"] * m["height"])
    if "small" in w:
        return min(scr, key=lambda m: m["width"] * m["height"])
    return None


# ------------------------------------------------------------------ windows
_LIST_WINDOWS = '''
tell application "System Events"
  set out to ""
  repeat with p in (every process whose visible is true and background only is false)
    set pname to name of p
    try
      repeat with w in (every window of p)
        set out to out & pname & "\t" & (name of w) & "\t" & (unix id of p) & "\n"
      end repeat
    end try
  end repeat
  return out
end tell
'''


def list_windows() -> list[dict]:
    """Open windows, as {hwnd, title, pid, app}. `hwnd` is "App\tTitle" rather than a number,
    because macOS has no window handle a script can hold on to; it is only ever passed back in here."""
    out = []
    for line in _osa(_LIST_WINDOWS).splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        app, title, pid = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not app:
            continue
        out.append({"hwnd": f"{app}\t{title}", "app": app, "title": title or app,
                    "pid": int(pid) if pid.isdigit() else None})
    return out


def active_window() -> dict:
    app = _osa('tell application "System Events" to get name of first process whose frontmost is true')
    title = _osa(f'tell application "System Events" to tell process "{app}" to get name of front window') if app else ""
    return {"hwnd": f"{app}\t{title}", "app": app, "title": title or app}


def focus_window(title_substring: str) -> dict | None:
    """Bring the best matching window's application to the front."""
    w = _find_window(title_substring)
    if not w:
        return None
    _osa(f'tell application "{w["app"]}" to activate')
    time.sleep(0.4)
    return w


def _find_window(title_substring: str) -> dict | None:
    """Best match on window title or application name, so "whatsapp" finds it however the
    window happens to be titled."""
    t = (title_substring or "").lower().strip()
    if not t:
        return None
    wins = list_windows()
    for w in wins:
        if t in w["title"].lower() or t in w["app"].lower():
            return w
    best, score = None, 0.0
    for w in wins:
        r = max(SequenceMatcher(None, t, w["title"].lower()).ratio(),
                SequenceMatcher(None, t, w["app"].lower()).ratio())
        if r > score:
            best, score = w, r
    return best if score > 0.6 else None


# ------------------------------------------------------------------ launching
def open_app(name: str) -> str:
    """Open an application by name, or anything `open` understands (a URL, a file, a uri scheme)."""
    n = (name or "").strip()
    if not n:
        return "open what, sir?"
    if "://" in n:
        _launch(["open", n])
        return f"opened {n}"
    r = subprocess.run(["open", "-a", n], capture_output=True, text=True)
    if r.returncode == 0:
        return f"opened {n}"
    # not an application name: let the OS work out what it is (a file, a folder, a URL)
    r2 = subprocess.run(["open", n], capture_output=True, text=True)
    if r2.returncode == 0:
        return f"opened {n}"
    match = _closest_app(n)
    if match:
        subprocess.run(["open", "-a", match], capture_output=True, text=True)
        return f"opened {match}"
    return f"I couldn't find an app called {n}"


def _closest_app(name: str) -> str | None:
    """Fuzzy match against what is actually installed, so "word" finds "Microsoft Word"."""
    names = _installed_apps()
    if not names:
        return None
    n = name.lower()
    exact = [a for a in names if n in a.lower()]
    if exact:
        return min(exact, key=len)
    best = max(names, key=lambda a: SequenceMatcher(None, n, a.lower()).ratio())
    return best if SequenceMatcher(None, n, best.lower()).ratio() > 0.6 else None


def _installed_apps() -> list[str]:
    out = []
    for d in ("/Applications", "/System/Applications", os.path.expanduser("~/Applications"),
              "/System/Applications/Utilities"):
        try:
            out += [f[:-4] for f in os.listdir(d) if f.endswith(".app")]
        except OSError:
            pass
    return sorted(set(out))


def _launch(cmd: list[str]) -> None:
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


# ------------------------------------------------------------------ mouse, keyboard, clipboard
def click(x: int, y: int, button: str = "left", double: bool = False, triple: bool = False) -> None:
    pyautogui.moveTo(int(x), int(y))
    time.sleep(0.05)
    if triple:
        pyautogui.tripleClick(button=button)
    elif double:
        pyautogui.doubleClick(button=button)
    else:
        pyautogui.click(button=button)


def type_text(text: str, interval: float = 0.01) -> None:
    pyautogui.write(text, interval=interval)


def hotkey(*keys: str) -> None:
    """Accepts Windows-style names so shared code can stay one codebase: ctrl maps to command,
    which is what that shortcut means on a Mac."""
    mapped = ["command" if k.lower() in ("ctrl", "control", "cmd", "command", "win") else k.lower() for k in keys]
    pyautogui.hotkey(*mapped)


def press(key: str, times: int = 1) -> None:
    pyautogui.press(key, presses=max(1, int(times)))


def scroll(amount: int, x: int | None = None, y: int | None = None) -> None:
    if x is not None and y is not None:
        pyautogui.moveTo(int(x), int(y))
    pyautogui.scroll(int(amount))


def cursor_pos() -> tuple[int, int]:
    """Where the mouse pointer is, in real desktop coordinates."""
    p = pyautogui.position()
    return int(p[0]), int(p[1])


def get_clipboard() -> str:
    try:
        return subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        log.debug("pbpaste failed", exc_info=True)
        return ""


def set_clipboard(text: str) -> None:
    try:
        subprocess.run(["pbcopy"], input=text, text=True, timeout=5)
    except Exception:
        log.debug("pbcopy failed", exc_info=True)


def lock_screen() -> None:
    """Sleep the display, which locks if "require password after sleep" is on (the default)."""
    cg = "/System/Library/CoreServices/Menu Extras/User.menu/Contents/Resources/CGSession"
    if os.path.exists(cg):
        subprocess.run([cg, "-suspend"], capture_output=True)
    else:
        subprocess.run(["pmset", "displaysleepnow"], capture_output=True)


def set_volume(percent: int) -> None:
    p = max(0, min(100, int(percent)))
    _osa(f"set volume output volume {p}")


_PLAYERS = ("Spotify", "Music")


def media(action: str) -> str:
    """Drive whatever is playing. AppleScript talks to Spotify and Music directly; anything else
    (a video in a browser) gets the space bar, which is what a person would press."""
    a = (action or "").strip().lower()
    verbs = {"play": "play", "pause": "pause", "playpause": "playpause", "next": "next track",
             "previous": "previous track", "prev": "previous track", "stop": "pause"}
    if a == "mute":
        _osa("set volume output muted not (output muted of (get volume settings))")
        return "toggled mute"
    verb = verbs.get(a)
    if not verb:
        return f"unknown media action {action!r}; use play, pause, next, previous, stop or mute"
    for app in _PLAYERS:
        running = _osa(f'tell application "System Events" to (name of processes) contains "{app}"')
        if running == "true":
            _osa(f'tell application "{app}" to {verb}')
            return f"{a} on {app}"
    pyautogui.press("space")
    return f"pressed space ({a} on whatever is in front)"


# ------------------------------------------------------------------ moving windows between screens
def move_window(title_substring: str, screen, layout: str = "maximize") -> str:
    """Move a window to a screen. layout: maximize | left | right | top | bottom | centre."""
    w = _find_window(title_substring)
    if not w:
        return f"I couldn't find a window matching {title_substring!r}"
    mon = resolve_screen(screen)
    if mon is None:
        return f"I couldn't work out which screen {screen!r} is"
    rect = _layout_rect(mon, layout)
    return _place(w, rect, mon, layout)


def _layout_rect(mon: dict, layout: str) -> tuple[int, int, int, int]:
    a = mon.get("work") or mon
    l, t, w, h = a["left"], a["top"], a["width"], a["height"]
    lay = (layout or "maximize").lower()
    if lay in ("left", "left half"):
        return l, t, w // 2, h
    if lay in ("right", "right half"):
        return l + w // 2, t, w // 2, h
    if lay in ("top", "top half"):
        return l, t, w, h // 2
    if lay in ("bottom", "bottom half"):
        return l, t + h // 2, w, h // 2
    if lay in ("centre", "center", "middle"):
        return l + w // 8, t + h // 8, int(w * 0.75), int(h * 0.75)
    return l, t, w, h


def _place(w: dict, rect: tuple[int, int, int, int], mon: dict, layout: str) -> str:
    """System Events works in points with the menu bar at the top of the main display, which is
    the same coordinate space mss reports, so the numbers go straight across."""
    l, t, width, height = rect
    app = w["app"]
    _osa(f'tell application "{app}" to activate')
    time.sleep(0.3)
    script = (f'tell application "System Events" to tell process "{app}"\n'
              f'  set position of front window to {{{l}, {t}}}\n'
              f'  set size of front window to {{{width}, {height}}}\n'
              f'end tell')
    _osa(script)
    time.sleep(0.2)
    got = _osa(f'tell application "System Events" to tell process "{app}" to get position of front window')
    if not got:
        return (f"I moved {app} to screen {mon['number']}, but macOS did not confirm it. "
                "Accessibility permission may not be granted yet.")
    return f"moved {app} to screen {mon['number']} ({layout})"


def open_app_on(name: str, screen=None, layout: str = "maximize", wait: float = 8.0) -> str:
    """Open an app and put it on a particular screen once its window exists."""
    msg = open_app(name)
    mon = resolve_screen(screen)
    if mon is None:
        return msg
    deadline = time.time() + wait
    target = name.strip().lower()
    while time.time() < deadline:
        w = _find_window(target)
        if w:
            return _place(w, _layout_rect(mon, layout), mon, layout)
        time.sleep(0.4)
    return f"{msg}, but its window did not appear in time to move it to screen {mon['number']}"


# ------------------------------------------------------------------ misc
def system_status() -> dict:
    """Battery, load and disk, for 'how is my laptop doing'."""
    import psutil
    out: dict = {}
    try:
        b = psutil.sensors_battery()
        if b:
            mins = b.secsleft // 60 if b.secsleft and b.secsleft > 0 else None
            out["battery"] = {"percent": round(b.percent), "plugged_in": bool(b.power_plugged),
                              "minutes_left": mins}
    except Exception:
        log.debug("battery unavailable", exc_info=True)
    try:
        out["cpu_percent"] = psutil.cpu_percent(interval=0.3)
        m = psutil.virtual_memory()
        out["memory"] = {"used_gb": round(m.used / 1e9, 1), "total_gb": round(m.total / 1e9, 1), "percent": m.percent}
    except Exception:
        log.debug("cpu/memory unavailable", exc_info=True)
    try:
        d = shutil.disk_usage("/")
        out["disk"] = {"free_gb": round(d.free / 1e9, 1), "total_gb": round(d.total / 1e9, 1)}
    except Exception:
        log.debug("disk unavailable", exc_info=True)
    try:
        import socket
        socket.create_connection(("1.1.1.1", 53), timeout=1.5).close()
        out["internet"] = True
    except Exception:
        out["internet"] = False
    return out
