"""Desktop control: screenshots, windows, launching apps, mouse and keyboard, clipboard."""
from __future__ import annotations
import base64
import io
import json
import logging
import os
import subprocess
import time
from difflib import SequenceMatcher
from functools import lru_cache

import pyautogui
import mss
from PIL import Image

log = logging.getLogger("atlas.desktop")
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.05


def mod_key() -> str:
    """The "do things to the app" modifier: control here, command on macOS."""
    return "ctrl"


def virtual_screen() -> dict:
    """Bounds of every monitor combined, plus each monitor on its own.

    mss numbers monitors from 1; index 0 is the union of them all. On a multi-monitor
    setup the union's origin is often negative (a screen placed left of or above the
    primary), so screenshot pixel (0, 0) is NOT desktop (0, 0) -- see to_screen().
    """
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
    """What a screenshot at these settings covers, so its pixels can be turned back into clicks."""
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


def list_windows() -> list[dict]:
    import win32gui, win32process
    out = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                out.append({"hwnd": hwnd, "title": title, "pid": pid})
    win32gui.EnumWindows(cb, None)
    return out


def active_window() -> dict:
    import win32gui
    hwnd = win32gui.GetForegroundWindow()
    return {"hwnd": hwnd, "title": win32gui.GetWindowText(hwnd)}


def focus_window(title_substring: str) -> dict | None:
    import win32gui, win32con
    wins = list_windows()
    best = None
    for w in wins:
        if title_substring.lower() in w["title"].lower():
            best = w
            break
    if not best and wins:
        best = max(wins, key=lambda w: SequenceMatcher(None, title_substring.lower(), w["title"].lower()).ratio())
        if SequenceMatcher(None, title_substring.lower(), best["title"].lower()).ratio() < 0.45:
            best = None
    if not best:
        return None
    hwnd = best["hwnd"]
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        # Windows blocks foreground stealing; ALT nudge makes SetForegroundWindow succeed.
        pyautogui.keyDown("alt"); pyautogui.keyUp("alt")
        win32gui.SetForegroundWindow(hwnd)
    except Exception as e:
        log.debug("focus failed: %s", e)
    return best


@lru_cache(maxsize=1)
def _start_apps() -> list[dict]:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30).stdout
        apps = json.loads(out or "[]")
        return apps if isinstance(apps, list) else [apps]
    except Exception as e:
        log.warning("Get-StartApps failed: %s", e)
        return []


def open_app(name: str) -> str:
    """Open an installed app by (fuzzy) name, a file, a folder, or a URL."""
    n = name.strip()
    if n.startswith(("http://", "https://", "mailto:", "whatsapp:")) or os.path.exists(n):
        os.startfile(n)
        return f"opened {n}"
    apps = _start_apps()
    if apps:
        scored = sorted(apps, key=lambda a: SequenceMatcher(None, n.lower(), a["Name"].lower()).ratio(), reverse=True)
        exact = [a for a in apps if a["Name"].lower() == n.lower() or n.lower() in a["Name"].lower()]
        best = exact[0] if exact else scored[0]
        if exact or SequenceMatcher(None, n.lower(), best["Name"].lower()).ratio() > 0.6:
            _launch(["explorer.exe", f"shell:AppsFolder\\{best['AppID']}"])
            time.sleep(1.5)
            return f"opened {best['Name']}"
    # fall back to `start` which resolves PATH executables and protocols
    _launch(["cmd", "/c", "start", "", n])
    return f"started {n}"


def _launch(cmd: list[str]) -> None:
    """Start a program without letting it inherit this process's stdio (which is the MCP pipe to Claude Code)."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=flags)


def click(x: int, y: int, button: str = "left", double: bool = False, triple: bool = False) -> None:
    # pyautogui refuses coordinates outside the primary monitor, so place the cursor
    # ourselves (SetCursorPos spans the whole virtual desktop, negatives included).
    import win32api
    win32api.SetCursorPos((int(x), int(y)))
    time.sleep(0.02)
    if triple:
        pyautogui.tripleClick(button=button)
    elif double:
        pyautogui.doubleClick(button=button)
    else:
        pyautogui.click(button=button)


def type_text(text: str, interval: float = 0.01) -> None:
    # pyautogui.write can't type non-ASCII; use clipboard paste for those.
    if all(ord(c) < 128 for c in text):
        pyautogui.write(text, interval=interval)
    else:
        set_clipboard(text)
        pyautogui.hotkey("ctrl", "v")


def hotkey(*keys: str) -> None:
    pyautogui.hotkey(*keys)


def press(key: str, times: int = 1) -> None:
    pyautogui.press(key, presses=times)


def scroll(amount: int, x: int | None = None, y: int | None = None) -> None:
    if x is not None and y is not None:
        import win32api
        win32api.SetCursorPos((int(x), int(y)))   # works across all monitors
        time.sleep(0.02)
        pyautogui.scroll(amount)
    else:
        pyautogui.scroll(amount)


def cursor_pos() -> tuple[int, int]:
    """Where the mouse pointer is, in real desktop coordinates."""
    p = pyautogui.position()
    return int(p[0]), int(p[1])


def get_clipboard() -> str:
    import win32clipboard
    win32clipboard.OpenClipboard()
    try:
        try:
            return win32clipboard.GetClipboardData(13)  # CF_UNICODETEXT
        except TypeError:
            return ""
    finally:
        win32clipboard.CloseClipboard()


def set_clipboard(text: str) -> None:
    import win32clipboard
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, 13)
    finally:
        win32clipboard.CloseClipboard()


def lock_screen() -> None:
    subprocess.run(["rundll32.exe", "user32.dll,LockWorkStation"])


def set_volume(percent: int) -> None:
    """0-100 via keyboard volume keys (no extra deps)."""
    percent = max(0, min(100, percent))
    for _ in range(50):
        pyautogui.press("volumedown")
    for _ in range(round(percent / 2)):
        pyautogui.press("volumeup")


# ---------------------------------------------------------------- multiple screens
def screens() -> list[dict]:
    """Every monitor with a stable, human number: screen 1 is the primary (the laptop panel here),
    the rest are numbered by position (left to right, then top to bottom). Also says where each
    sits relative to the primary so "the top screen" / "the left screen" resolve too."""
    import win32api
    mons = []
    with mss.mss() as sct:
        mss_list = sct.monitors[1:]
    for h, _, _ in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(h)
        l, t, r, b = info["Monitor"]
        wl, wt, wr, wb = info["Work"]
        idx = next((i for i, m in enumerate(mss_list, start=1) if m["left"] == l and m["top"] == t), None)
        mons.append({"device": info["Device"], "primary": bool(info["Flags"] & 1), "left": l, "top": t, "width": r - l, "height": b - t,
                     "work": {"left": wl, "top": wt, "width": wr - wl, "height": wb - wt}, "mss_index": idx})
    prim = next((m for m in mons if m["primary"]), mons[0])
    others = sorted((m for m in mons if m is not prim), key=lambda m: (m["left"], m["top"]))
    ordered = [prim] + others
    for n, m in enumerate(ordered, start=1):
        m["number"] = n
        cx, cy = m["left"] + m["width"] / 2, m["top"] + m["height"] / 2
        pcx, pcy = prim["left"] + prim["width"] / 2, prim["top"] + prim["height"] / 2
        if m is prim:
            pos = "primary (laptop panel)"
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
    if which is None or which == "" or which == 0:
        return None
    if isinstance(which, int) or str(which).strip().isdigit():
        n = int(which)
        return next((m for m in scr if m["number"] == n), None)
    w = str(which).lower()
    if any(k in w for k in ("primary", "laptop", "main")):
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


def _find_window(title_substring: str) -> dict | None:
    wins = list_windows()
    t = title_substring.lower()
    for w in wins:
        if t in w["title"].lower():
            return w
    if wins:
        best = max(wins, key=lambda w: SequenceMatcher(None, t, w["title"].lower()).ratio())
        if SequenceMatcher(None, t, best["title"].lower()).ratio() >= 0.45:
            return best
    return None


def move_window(title_substring: str, screen, layout: str = "maximize") -> str:
    """Move a window onto a screen. layout: maximize | left | right | full (unmaximized, fills the work area)."""
    import win32gui, win32con
    target = resolve_screen(screen)
    if not target:
        return f"unknown screen {screen!r}; screens are: " + "; ".join(m["label"] for m in screens())
    w = _find_window(title_substring)
    if not w:
        return f"no window matching {title_substring!r}"
    hwnd = w["hwnd"]
    wa = target["work"]
    maximized = win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED   # pywin32 has no IsZoomed
    if win32gui.IsIconic(hwnd) or maximized:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        time.sleep(0.15)
    if layout == "left":
        rect = (wa["left"], wa["top"], wa["width"] // 2, wa["height"])
    elif layout == "right":
        rect = (wa["left"] + wa["width"] // 2, wa["top"], wa["width"] - wa["width"] // 2, wa["height"])
    else:
        rect = (wa["left"], wa["top"], wa["width"], wa["height"])
    _place(hwnd, rect)
    if layout == "maximize":
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
    focus_window(w["title"])
    return f"moved '{w['title']}' to screen {target['number']} ({target['position']}), {layout}"


def _frame_rect(hwnd) -> tuple[int, int, int, int]:
    """What the window actually looks like on screen. GetWindowRect includes the invisible
    resize border, several pixels wide, which would throw off a half-screen split."""
    import ctypes
    from ctypes import wintypes
    import win32gui
    r = wintypes.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(int(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        return win32gui.GetWindowRect(hwnd)   # DWMWA_EXTENDED_FRAME_BOUNDS unavailable
    return r.left, r.top, r.right, r.bottom


def _place(hwnd, rect: tuple[int, int, int, int], tries: int = 4) -> tuple[int, int, int, int]:
    """Put a window exactly where asked, then measure and correct.

    Windows rescales the size we pass whenever a window carries a different DPI from the
    monitor it lands on, so a single SetWindowPos comes out wrong (1.5x here). Measuring the
    result and nudging converges in a pass or two without modelling the scaling at all.
    """
    import win32gui, win32con
    want_x, want_y, want_w, want_h = rect
    for _ in range(tries):
        time.sleep(0.08)
        fl, ft, fr, fb = _frame_rect(hwnd)
        dx, dy = want_x - fl, want_y - ft
        dw, dh = want_w - (fr - fl), want_h - (fb - ft)
        if max(abs(dx), abs(dy), abs(dw), abs(dh)) <= 2:
            break
        wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
        win32gui.SetWindowPos(hwnd, 0, wl + dx, wt + dy, (wr - wl) + dw, (wb - wt) + dh,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
    return _frame_rect(hwnd)


def open_app_on(name: str, screen=None, layout: str = "maximize", wait: float = 8.0) -> str:
    """Open an app and, if a screen is given, park its window there once it appears."""
    before = {w["hwnd"] for w in list_windows()}
    result = open_app(name)
    if screen in (None, "", 0):
        return result
    target = resolve_screen(screen)
    if not target:
        return result + f"; unknown screen {screen!r}"
    # A file path or URL never appears in a window title, so key on the file's own name instead, and never
    # pick one of Atlas's own windows (the orb badge is a window called "tk"): moving or maximising that
    # is what put a white box behind the orb.
    key = os.path.splitext(os.path.basename(name.strip().rstrip("\/")))[0].lower() if os.path.exists(name.strip())         else name.lower().split()[0]
    own = ("tk", "atlas", "rzmonitorforegroundwindow", "nvidia geforce overlay", "program manager")
    ok = lambda w: w["title"].strip().lower() not in own
    deadline = time.time() + wait
    candidate = None
    while time.time() < deadline and not candidate:
        time.sleep(0.5)
        new = [w for w in list_windows() if w["hwnd"] not in before and ok(w)]
        candidate = next((w for w in new if key in w["title"].lower()), None) or (new[0] if new else None)
        if not candidate:   # app was already running: fall back to any window with the name
            candidate = next((w for w in list_windows() if ok(w) and key in w["title"].lower()), None)
    if not candidate:
        return result + "; its window did not appear in time, so it was left where it opened"
    return result + "; " + move_window(candidate["title"], target["number"], layout)


# ---------------------------------------------------------------- media + machine
_MEDIA_KEYS = {"playpause": "playpause", "play": "playpause", "pause": "playpause",
               "next": "nexttrack", "skip": "nexttrack", "previous": "prevtrack", "back": "prevtrack",
               "stop": "stop", "mute": "volumemute"}


def media(action: str) -> str:
    """Drive whatever is playing (Spotify, YouTube, a video) with the standard media keys."""
    key = _MEDIA_KEYS.get(action.strip().lower())
    if not key:
        return f"unknown media action {action!r}; use play, pause, next, previous, stop or mute"
    pyautogui.press(key)
    return f"pressed {action}"


def system_status() -> dict:
    """Battery, load and disk, for 'how is my laptop doing'."""
    import shutil as _shutil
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
        d = _shutil.disk_usage("C:\\")
        out["disk_c"] = {"free_gb": round(d.free / 1e9, 1), "total_gb": round(d.total / 1e9, 1)}
    except Exception:
        log.debug("disk unavailable", exc_info=True)
    try:
        import socket
        socket.create_connection(("1.1.1.1", 53), timeout=1.5).close()
        out["internet"] = True
    except Exception:
        out["internet"] = False
    return out
