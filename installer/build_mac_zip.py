"""Build the macOS installer bundle.

A .pkg can only be built on a Mac (pkgbuild is macOS-only), so this produces the next best
thing and the only thing buildable from Windows: a zip whose first item is a double-clickable
installer script.

    Atlas-Mac-Installer.zip
      READ ME FIRST.txt
      Install Atlas.command      <- right-click, Open
      Atlas/...                  <- the payload

Two things a naive zip gets wrong, which is why this is a script rather than a shell one-liner:
executable bits (macOS will not run a script without one) and line endings (CRLF makes bash
fail with "bad interpreter"). Both are forced here.

    python installer/build_mac_zip.py [output.zip]
"""
from __future__ import annotations
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MACDIR = ROOT / "installer" / "macos"
EXTRA = ["data/models/speaker_embedding.onnx"]          # ships: cannot be fetched at runtime
EXEC_SUFFIXES = {".sh", ".command"}


def tracked_files() -> list[str]:
    """Only what git tracks, so config.local.yaml, data/ and .venv can never leak in."""
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [line for line in out.stdout.splitlines() if line.strip()]


def add(zf: zipfile.ZipFile, arcname: str, data: bytes, executable: bool) -> None:
    if arcname.endswith((".sh", ".command", ".txt", ".md", ".yaml", ".yml", ".py", ".js", ".css", ".html")):
        data = data.replace(b"\r\n", b"\n")             # CRLF breaks bash on macOS
    info = zipfile.ZipInfo(arcname)
    info.date_time = (2026, 1, 1, 0, 0, 0)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o755 if executable else 0o644) << 16
    info.create_system = 3                              # Unix, so the mode bits are honoured
    zf.writestr(info, data)


def main() -> int:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "installer" / "output" / "Atlas-Mac-Installer.zip"
    target.parent.mkdir(parents=True, exist_ok=True)

    launcher = MACDIR / "Install Atlas.command"
    readme = MACDIR / "READ ME FIRST.txt"
    for f in (launcher, readme):
        if not f.exists():
            print(f"missing: {f}")
            return 1

    files = tracked_files()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        add(zf, "READ ME FIRST.txt", readme.read_bytes(), executable=False)
        add(zf, "Install Atlas.command", launcher.read_bytes(), executable=True)
        for rel in files:
            if rel.startswith("installer/"):            # don't ship the build tooling
                continue
            src = ROOT / rel
            if not src.exists():
                continue
            add(zf, f"Atlas/{rel}", src.read_bytes(), executable=src.suffix in EXEC_SUFFIXES)
        for rel in EXTRA:
            src = ROOT / rel
            if src.exists():
                add(zf, f"Atlas/{rel}", src.read_bytes(), executable=False)

    size = target.stat().st_size / 1e6
    with zipfile.ZipFile(target) as zf:
        names = zf.namelist()
        launcher_mode = (zf.getinfo("Install Atlas.command").external_attr >> 16) & 0o777
        crlf = [n for n in names if n.endswith((".sh", ".command")) and b"\r\n" in zf.read(n)]
    print(f"{target}  ({len(names)} files, {size:.0f} MB)")
    print(f"  Install Atlas.command mode {oct(launcher_mode)} {'OK' if launcher_mode & 0o111 else 'NOT EXECUTABLE'}")
    print(f"  CRLF in shell scripts: {crlf or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
