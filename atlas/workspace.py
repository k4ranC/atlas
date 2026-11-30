"""Where he left off, per module.

"Resume HPC" should reopen the file he was in and say what was left, instead of him hunting for
it. One record per module: what he was working in, where it lives (a path or URL, and on which
machine), and the next step. The brain writes it when he stops or switches, and reads it back.
"""
from __future__ import annotations
import json
import threading
from datetime import datetime

from .config import DATA

PATH = DATA / "workspace.json"
_lock = threading.Lock()


def _load() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _key(module: str) -> str:
    return " ".join(module.lower().split())


def save(module: str, what: str, where: str = "", next_step: str = "", machine: str = "") -> dict:
    rec = {"module": module.strip(), "what": what.strip(), "where": where.strip(), "next": next_step.strip(),
           "machine": machine.strip(), "at": datetime.now().isoformat()}
    with _lock:
        d = _load()
        d[_key(module)] = rec
        PATH.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    return rec


def get(module: str = "") -> list[dict]:
    """The record for one module (loose match on the name), or every module newest first."""
    d = _load()
    if module:
        # "hpc" should find "High-performance Computing": go through the course list's short names and codes.
        keys = {_key(module)}
        try:
            from .courses import all_courses
            for c in all_courses(with_progress=False):
                if any(_key(module) in _key(str(c.get(f) or "")) or _key(str(c.get(f) or "")) == _key(module)
                       for f in ("short", "code", "name") if c.get(f)):
                    keys.add(_key(c.get("name") or ""))
        except Exception:
            pass
        hits = [r for key, r in d.items() if any(k in key or key in k for k in keys if k)]
    else:
        hits = list(d.values())
    return sorted(hits, key=lambda r: r["at"], reverse=True)


def ago(rec: dict) -> str:
    try:
        mins = int((datetime.now() - datetime.fromisoformat(rec["at"])).total_seconds() // 60)
    except (KeyError, ValueError):
        return ""
    return "just now" if mins < 2 else f"{mins} min ago" if mins < 90 else f"{mins // 60} h ago" if mins < 36 * 60 else f"{mins // 1440} days ago"


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    PATH = Path(tempfile.mkdtemp()) / "workspace.json"
    save("High-performance Computing", "queue_parallel.c", "~/Desktop/cw2/queue_parallel.c", "fix the OpenMP reduction", "Mac")
    assert get("hpc") == [] and get("performance")[0]["next"] == "fix the OpenMP reduction"
    save("Algorithms", "CW1 proof write-up", "Overleaf: Coursework_1 (Copy)")
    assert [r["module"] for r in get()] == ["Algorithms", "High-performance Computing"]
    assert ago(get("algo")[0]) == "just now"
    print("workspace self-check passed")
