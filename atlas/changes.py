"""A short log of what changed in Atlas and when (restarts and applied fixes), for the dashboard."""
from __future__ import annotations
import json
import logging
from datetime import datetime

from .config import DATA

log = logging.getLogger("atlas.changes")
PATH = DATA / "changes.jsonl"
KEEP = 60


def record(text: str) -> None:
    text = " ".join((text or "").split())[:200]
    if not text:
        return
    try:
        lines = PATH.read_text(encoding="utf-8").splitlines() if PATH.exists() else []
        lines.append(json.dumps({"at": datetime.now().strftime("%Y-%m-%dT%H:%M"), "text": text}, ensure_ascii=False))
        PATH.write_text("\n".join(lines[-KEEP:]) + "\n", encoding="utf-8")
    except Exception:
        log.debug("could not record change", exc_info=True)


def recent(n: int = 5) -> list[dict]:
    try:
        rows = [json.loads(x) for x in PATH.read_text(encoding="utf-8").splitlines() if x.strip()]
    except Exception:
        return []
    return list(reversed(rows[-n:]))
