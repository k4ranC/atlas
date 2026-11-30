"""Boot guard: make sure Atlas can actually start before the launcher runs it.

Atlas is now allowed to edit its own code. A bad edit could stop it importing, which would leave it
down. This runs first: it tries to import the whole app; if that fails, it discards uncommitted changes,
and if it still fails, rolls back committed changes one at a time, until Atlas imports again. So a broken
self-edit self-heals on the next start instead of bricking Atlas.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MODS = "import atlas.main, atlas.tools_server, atlas.server, atlas.brain, atlas.scheduler, atlas.selfheal"


def _imports_ok() -> tuple[bool, str]:
    r = subprocess.run([str(PY), "-c", MODS], cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    return r.returncode == 0, (r.stdout + r.stderr)[-1200:]


def _git(*a) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *a], cwd=str(ROOT), capture_output=True, text=True)


def main() -> int:
    ok, err = _imports_ok()
    if ok:
        return 0
    print("[bootguard] Atlas will not import; attempting recovery.\n" + err, file=sys.stderr)

    if (ROOT / ".git").exists():
        # 1) throw away any uncommitted edit (the usual cause: a live self-edit that broke something)
        if _git("status", "--porcelain").stdout.strip():
            _git("stash", "push", "-u", "-m", "bootguard: broken self-edit")
            ok, err = _imports_ok()
            if ok:
                print("[bootguard] recovered by stashing uncommitted changes.", file=sys.stderr)
                return 0
        # 2) roll back committed changes until it imports (cap the walk-back)
        for _ in range(10):
            if not _git("rev-parse", "HEAD~1").stdout.strip():
                break
            _git("reset", "--hard", "HEAD~1")
            ok, err = _imports_ok()
            if ok:
                print("[bootguard] recovered by rolling back to a working commit.", file=sys.stderr)
                return 0

    print("[bootguard] could NOT recover automatically. Starting anyway; check data/atlas.log.\n" + err, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
