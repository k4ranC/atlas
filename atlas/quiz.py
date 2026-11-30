"""Spoken quizzes from his own notes, spaced out so the things he gets wrong come back sooner.

The brain writes the cards (it reads his Obsidian notes and turns them into questions); this only
keeps them and decides what is due. A Leitner box per card: right moves it up a box and further
out, wrong sends it back to the start, so tomorrow's quiz is mostly what he hasn't got yet.
"""
from __future__ import annotations
import json
import logging
import threading
import uuid
from datetime import date, timedelta

from .config import DATA

log = logging.getLogger("atlas.quiz")
PATH = DATA / "quiz.json"
_lock = threading.Lock()
GAPS = [0, 1, 3, 7, 14, 30]     # days until a card comes back, by box; box 0 is "again today"
KNOWN_FROM = 4                   # a card this far up counts as learnt


def _load() -> list[dict]:
    if not PATH.exists():
        return []
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        log.exception("quiz.json unreadable")
        return []


def _save(cards: list[dict]) -> None:
    PATH.write_text(json.dumps(cards, indent=1, ensure_ascii=False), encoding="utf-8")


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def _matches(card: dict, module: str) -> bool:
    m = _norm(module)
    return not m or m in _norm(card["module"]) or m in _norm(card.get("topic", ""))


def add(module: str, cards: list[dict], topic: str = "", source: str = "") -> int:
    """Add {q, a} cards under a module (and optionally a topic, e.g. the lecture). Repeats are skipped."""
    with _lock:
        have = _load()
        seen = {_norm(c["q"]) for c in have}
        new = []
        for c in cards:
            q, a = str(c.get("q", "")).strip(), str(c.get("a", "")).strip()
            if q and a and _norm(q) not in seen:
                seen.add(_norm(q))
                new.append({"id": uuid.uuid4().hex[:8], "module": module.strip(), "topic": topic.strip(),
                            "q": q, "a": a, "source": source, "box": 0, "due": date.today().isoformat(),
                            "right": 0, "wrong": 0})
        _save(have + new)
        return len(new)


def due(module: str = "", count: int = 1) -> list[dict]:
    """The next cards to ask: overdue first, then the lowest box (the least known)."""
    today = date.today().isoformat()
    cards = [c for c in _load() if c["due"] <= today and _matches(c, module)]
    return sorted(cards, key=lambda c: (c["due"], c["box"]))[:max(1, count)]


def grade(card_id: str, result: str) -> dict:
    """result: right, close (keeps its box) or wrong (back to the start)."""
    with _lock:
        cards = _load()
        c = next((c for c in cards if c["id"] == card_id), None)
        if not c:
            raise ValueError(f"no quiz card {card_id}")
        r = result.strip().lower()
        if r not in ("right", "close", "wrong"):
            raise ValueError("result must be right, close or wrong")
        c["box"] = min(c["box"] + 1, len(GAPS) - 1) if r == "right" else 0 if r == "wrong" else c["box"]
        c["right" if r == "right" else "wrong"] += r != "close"
        c["due"] = (date.today() + timedelta(days=GAPS[c["box"]])).isoformat()
        _save(cards)
        return c


def remove(card_id: str) -> bool:
    with _lock:
        cards = _load()
        keep = [c for c in cards if c["id"] != card_id]
        _save(keep)
        return len(keep) < len(cards)


def status() -> list[dict]:
    """Per module: how many cards, how many due today, how many learnt."""
    today = date.today().isoformat()
    out: dict[str, dict] = {}
    for c in _load():
        s = out.setdefault(c["module"], {"module": c["module"], "cards": 0, "due": 0, "learnt": 0})
        s["cards"] += 1
        s["due"] += c["due"] <= today
        s["learnt"] += c["box"] >= KNOWN_FROM
    return list(out.values())


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    PATH = Path(tempfile.mkdtemp()) / "quiz.json"
    assert add("Algorithms", [{"q": "What does Cook-Levin prove?", "a": "SAT is NP-complete"},
                              {"q": "what does  cook-levin prove?", "a": "dup"}], topic="NP") == 1
    c = due("algo")[0]
    assert grade(c["id"], "right")["due"] == (date.today() + timedelta(days=1)).isoformat()
    assert due("algo") == [] and status()[0]["due"] == 0
    assert grade(c["id"], "wrong")["box"] == 0 and due("NP")[0]["id"] == c["id"]
    assert grade(c["id"], "close")["box"] == 0
    print("quiz self-check passed")
