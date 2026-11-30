from __future__ import annotations
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

ROOT = Path(__file__).resolve().parent.parent


def _deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> dict:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    local = ROOT / "config.local.yaml"
    if local.exists():
        cfg = _deep_merge(cfg, yaml.safe_load(local.read_text(encoding="utf-8")) or {})
    return cfg


CONFIG = load_config()

# Where habits, deadlines, reminders, credentials and the rest actually live. Defaults to a folder
# next to the code, but storage.data_dir in config.local.yaml can point it at a folder synced by
# OneDrive/iCloud/etc instead -- so a second install on another machine shares the same state
# (and picks up where the first left off) rather than starting from empty. Per-install, so it
# belongs in config.local.yaml, not config.yaml: each machine names its own synced path.
_data_override = (CONFIG.get("storage", {}) or {}).get("data_dir")
DATA = Path(_data_override).expanduser() if _data_override else (ROOT / "data")
DATA.mkdir(parents=True, exist_ok=True)

# A second, narrower folder for state that must NOT follow storage.data_dir to a shared location --
# which microphone is listening, where this machine's badge sits on screen, this process's own
# session id. Two installs sharing DATA should share habits and deadlines; muting the mic on one
# must never silently mute the other, so anything keyed to "this physical machine" lives here
# instead, always next to the code, never redirected.
LOCAL_DATA = ROOT / "data"
LOCAL_DATA.mkdir(parents=True, exist_ok=True)


LOCATION_TZ_MAX_AGE_S = 14 * 86400   # same horizon as the weather: an older fix says nothing about today


def _location_timezone() -> str | None:
    """The zone of wherever the phone last said he is (places.report_location stores it), if recent."""
    try:
        cur = json.loads((DATA / "places.json").read_text(encoding="utf-8")).get("current") or {}
    except Exception:
        return None
    if cur.get("tz") and time.time() - float(cur.get("ts") or 0) <= LOCATION_TZ_MAX_AGE_S:
        return str(cur["tz"])
    return None


def local_timezone() -> str:
    """The timezone to show times in: wherever his phone says he is, else the laptop's own.

    It used to come from location.timezone in the config, which is whatever city was typed during
    setup and then never changes. Travel, and every calendar silently renders in the old city --
    a saved "Singapore" was putting a London day seven hours out. The laptop's clock was the next
    answer, but the Windows laptop stays at home in Leeds while he travels, so his phone's last
    location wins when there is a recent one. The config value is only a fallback for when nothing
    else can be read, and setting location.timezone_follows_laptop: false pins it.
    """
    loc = CONFIG.get("location", {}) or {}
    if loc.get("timezone_follows_laptop") is False:
        return str(loc.get("timezone") or "UTC")
    here = _location_timezone()
    if here:
        return here
    try:
        from tzlocal import get_localzone_name
        name = get_localzone_name()
        if name:
            return str(name)
    except Exception:
        pass
    return str(loc.get("timezone") or "UTC")


def now_here() -> datetime:
    """Wall-clock time where he is, naive. datetime.now() is the laptop's, which may be an ocean away."""
    return datetime.now(ZoneInfo(local_timezone())).replace(tzinfo=None)


def to_machine(dt: datetime) -> datetime:
    """A naive time he gave in his own zone, as naive laptop time, which is what the scheduler runs on."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(local_timezone()))
    return dt.astimezone().replace(tzinfo=None)


def from_machine(dt: datetime) -> datetime:
    """The reverse: a naive laptop time, as naive time where he is, for saying back to him."""
    return dt.astimezone(ZoneInfo(local_timezone())).replace(tzinfo=None)


_dpi_done = False


def ensure_dpi_aware() -> None:
    """Tell Windows this process reports real pixels, before anything asks it for any.

    Without it, Windows hands a scaled-down view of the desktop to anything that asks -- window
    geometry, mouse positions, GetSystemMetrics -- while screen captures still come back at full
    resolution. The two then disagree, so a point Atlas reads off a screenshot is drawn or
    clicked somewhere else entirely. It is a process-wide setting that only takes effect before
    the first window exists, so it is done once, at startup, rather than by whichever of the badge
    or the pointing layer happens to start first.
    """
    global _dpi_done
    if _dpi_done or not IS_WIN:
        _dpi_done = True
        return
    _dpi_done = True
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)          # per-monitor aware
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()               # older Windows
    except Exception:
        logging.getLogger("atlas.config").debug("could not set DPI awareness", exc_info=True)


def load_secrets() -> dict:
    p = DATA / "secrets.yaml"
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def _remote_hands() -> dict:
    """Other machines this brain can reach, each as a second set of the same tools.

    One brain, several bodies. The brain runs in one place; another machine runs the same tool
    server with --remote, and is listed here so Claude can call its screen, its windows and its
    files as well as this one's. The tools arrive namespaced by the name given here, so
    see_screen on the laptop and see_screen on the Mac are different tools and never ambiguous.

    The token is the remote machine's own, copied across; it is not derived from anything, so
    getting it wrong fails closed with a 401 rather than silently reaching the wrong box.
    """
    out = {}
    for name, h in ((CONFIG.get("hands") or {}).items() if CONFIG else ()):
        if not isinstance(h, dict) or not h.get("host") or not h.get("token"):
            continue
        if h.get("enabled") is False:
            continue
        port = int(h.get("port") or 8766)
        out[str(name)] = {"type": "http",
                          "url": f"http://{h['host']}:{port}/mcp",
                          "headers": {"Authorization": f"Bearer {h['token']}"}}
    return out


def ensure_claude_files() -> None:
    """mcp.json and atlas_settings.json name this machine's install path, so they are generated at
    startup rather than committed: a copy of Atlas on another laptop writes its own."""
    secrets = (DATA / "secrets.yaml").as_posix()
    servers = {"atlas": {
        "command": "uv", "args": ["run", "--directory", str(ROOT), "python", "-m", "atlas.tools_server"]}}
    servers.update(_remote_hands())
    # Plugins the user installed for their own coding sessions load into Atlas's brain too, unless
    # switched off here: a coding-style plugin had been telling Atlas to act as "a lazy senior
    # developer" in every conversation for a week before anyone noticed.
    try:
        user_plugins = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8")).get("enabledPlugins") or {}
    except (OSError, ValueError):
        user_plugins = {}
    # Claude Code refuses to switch to a model its catalog doesn't know yet ("isn't described by this
    # version's model catalog"), and the router's set_model was failing silently for Haiku 5.5 and Fable 5.2.
    # behavesAs lends each one the capabilities of a known model with the same API surface (adaptive thinking,
    # effort levels; not Haiku 4.5, whose thinking budget Haiku 5.5 rejects). The model ID sent is unchanged.
    # ponytail: drop a row once `claude -p --model <id>` stops warning "unrecognized_model".
    behaves_as = {"claude-haiku-5-5": "claude-opus-5-5", "claude-fable-5-2": "claude-fable-5-1"}
    tiers = (CONFIG.get("brain") or {}).get("models") or {}
    picker = [{"model": m, "behavesAs": behaves_as[m]} for m in tiers.values() if m in behaves_as]
    want = {
        ROOT / "mcp.json": {"mcpServers": servers},
        # Atlas may edit its own code, but never the file holding the user's passwords and tokens.
        ROOT / "atlas_settings.json": {"permissions": {"deny": [f"{v}({secrets})" for v in ("Edit", "Read")]},   # Edit covers every file-writing tool
                                       "enabledPlugins": {name: False for name in user_plugins},
                                       **({"modelPicker": {"options": picker}} if picker else {})},
    }
    for path, body in want.items():
        text = json.dumps(body, indent=2)
        try:
            if not path.exists() or path.read_text(encoding="utf-8").strip() != text:
                path.write_text(text, encoding="utf-8")
        except OSError:
            pass

# Last: _remote_hands() reads CONFIG, which is built above.
ensure_claude_files()
