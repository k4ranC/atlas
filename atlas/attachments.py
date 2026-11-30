"""Photos, videos and documents handed to Atlas for context.

Staged, not acted on. Dropping a file into the HUD does not start a turn: it waits, and is
mentioned to the brain alongside whatever is said next, so "what's wrong with this?" and the
picture arrive together. Claude Code can open an image or PDF file by path, so the brain is told
where each one is rather than having the bytes pushed into the conversation.

Video is handled by sampling frames rather than handing over the file, because the model reads
images, not video. ffmpeg does that when it is installed; without it a video is still accepted and
the brain is told it cannot be viewed, which is better than failing the upload.
"""
from __future__ import annotations
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .config import DATA

log = logging.getLogger("atlas.attachments")

DIR = DATA / "attachments"
MAX_BYTES = 80 * 1024 * 1024
MAX_STAGED = 4
KEEP_HOURS = 48                      # staged files are tidied up after this long
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
DOC_EXT = {".pdf", ".txt", ".md", ".csv", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"}
VIDEO_FRAMES = 6                     # frames sampled across a video, evenly spaced

_lock = threading.Lock()
_staged: list[dict] = []


def _tool(name: str) -> str | None:
    """Find ffmpeg/ffprobe, checking PATH first and then where the usual installers put them.

    PATH alone is not enough: a package manager updates the PATH of *new* shells, so a machine
    that installs ffmpeg while Atlas is running still fails to find it until a restart. Looking
    in the known locations means it starts working straight away.
    """
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    candidates = [
        home / "AppData/Local/Microsoft/WinGet/Links" / f"{name}.exe",          # winget shim
        Path("C:/ProgramData/chocolatey/bin") / f"{name}.exe",                  # chocolatey
        Path("C:/ffmpeg/bin") / f"{name}.exe",                                  # manual unzip
        Path("/opt/homebrew/bin") / name, Path("/usr/local/bin") / name,        # macOS
        Path("/usr/bin") / name,
    ]
    candidates += sorted((home / "AppData/Local/Microsoft/WinGet/Packages").glob(f"*FFmpeg*/**/bin/{name}.exe"))
    for c in candidates:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            pass
    return None


def _ffmpeg() -> str | None:
    return _tool("ffmpeg")


def stage(data: bytes, filename: str) -> tuple[bool, str, str]:
    """Save an upload and queue it for the next turn. Returns (ok, message, path)."""
    if not data:
        return False, "empty file", ""
    if len(data) > MAX_BYTES:
        return False, f"too big ({len(data) / 1e6:.0f} MB, limit {MAX_BYTES // 1_000_000} MB)", ""
    ext = Path(filename).suffix.lower()
    if ext not in IMAGE_EXT and ext not in VIDEO_EXT and ext not in DOC_EXT:
        return False, f"{ext or 'that'} is not a file Atlas can attach", ""

    DIR.mkdir(parents=True, exist_ok=True)
    _tidy()
    safe = "".join(c for c in Path(filename).stem if c.isalnum() or c in "-_ ").strip()[:40] or "attachment"
    dest = DIR / f"{int(time.time())}-{safe}{ext}"
    try:
        dest.write_bytes(data)
    except OSError as e:
        log.exception("could not save attachment")
        return False, f"could not save it: {e}", ""

    kind = "video" if ext in VIDEO_EXT else "image" if ext in IMAGE_EXT else "document"
    item = {"path": str(dest), "name": Path(filename).name, "kind": kind, "at": time.time(), "frames": []}
    if kind == "video":
        item["frames"] = _sample_frames(dest)
    with _lock:
        _staged.append(item)
        del _staged[:-MAX_STAGED]                 # keep only the most recent few
    log.info("attached %s (%s, %.1f MB)", dest.name, kind, len(data) / 1e6)
    return True, "attached", str(dest)


def _sample_frames(video: Path) -> list[str]:
    """Evenly spaced stills from a video, since the model reads images rather than video."""
    ff = _ffmpeg()
    if not ff:
        log.info("no ffmpeg: %s cannot be looked at", video.name)
        return []
    out_dir = video.with_suffix("")
    out_dir.mkdir(exist_ok=True)
    try:
        dur = _duration(video)
        if dur <= 0:
            return []
        step = max(dur / (VIDEO_FRAMES + 1), 0.5)
        frames = []
        for i in range(1, VIDEO_FRAMES + 1):
            at = min(step * i, max(dur - 0.2, 0))
            target = out_dir / f"frame{i:02d}.jpg"
            r = subprocess.run([ff, "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(video),
                                "-frames:v", "1", "-vf", "scale=1024:-1", str(target)],
                               capture_output=True, timeout=60)
            if r.returncode == 0 and target.exists():
                frames.append(str(target))
        log.info("sampled %d frames from %s", len(frames), video.name)
        return frames
    except Exception:
        log.exception("could not sample video frames")
        return []


def _duration(video: Path) -> float:
    probe = _tool("ffprobe")
    if not probe:
        return 0.0
    try:
        r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
                           capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def pending() -> list[dict]:
    with _lock:
        return list(_staged)


def drop(index: int) -> bool:
    with _lock:
        if 0 <= index < len(_staged):
            _staged.pop(index)
            return True
        return False


def drop_paths(paths) -> int:
    """Unstage exactly these files, leaving anything else on the strip alone.

    Used when something staged automatically turns out not to be wanted -- a screen capture taken
    by a shortcut he then said nothing after. Clearing the whole strip would be wrong there,
    because a photo he dropped in himself is not the thing that went stale.
    """
    want = {str(p) for p in (paths or []) if p}
    if not want:
        return 0
    with _lock:
        before = len(_staged)
        _staged[:] = [a for a in _staged if a.get("path") not in want]
        return before - len(_staged)


def clear() -> None:
    with _lock:
        _staged.clear()


def describe_for_brain() -> str:
    """The line appended to a request so the brain knows what it has been handed, and where.

    Paths, not bytes: Claude Code opens image files itself with Read, so this keeps the
    conversation small and lets it look only at what it actually needs.
    """
    items = pending()
    if not items:
        return ""
    lines = ["", "[The user attached the following. Use your Read tool on these paths to look at them.]"]
    for it in items:
        if it["kind"] == "image":
            lines.append(f"- image: {it['name']} -> {it['path']}")
        elif it["kind"] == "document":
            lines.append(f"- document: {it['name']} -> {it['path']}")
        elif it["frames"]:
            lines.append(f"- video: {it['name']} ({len(it['frames'])} frames sampled across it):")
            lines += [f"    {f}" for f in it["frames"]]
        else:
            lines.append(f"- video: {it['name']} -> {it['path']} "
                         "(cannot be viewed: ffmpeg is not installed on this machine, so say so)")
    return "\n".join(lines)


def _tidy() -> None:
    """Delete anything older than KEEP_HOURS, so uploads don't accumulate forever."""
    cutoff = time.time() - KEEP_HOURS * 3600
    try:
        for f in DIR.iterdir():
            try:
                if f.stat().st_mtime < cutoff:
                    shutil.rmtree(f) if f.is_dir() else f.unlink()
            except OSError:
                pass
    except OSError:
        pass
