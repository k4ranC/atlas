"""Study timer with a log: focus blocks per module that Atlas announces, and hours totted up afterwards."""
from __future__ import annotations
import json
import logging
import threading
from datetime import datetime, timedelta

from .config import DATA, CONFIG
from . import reminders as rem

log = logging.getLogger("atlas.study")
PATH = DATA / "study.json"
_lock = threading.Lock()
FMT = "%Y-%m-%dT%H:%M:%S"

# The user's modules, from config (study.modules). Empty is fine: whatever they name becomes the module.
DEFAULT_MODULES = [str(m) for m in ((CONFIG.get("study") or {}).get("modules") or [])]


def _load() -> dict:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("modules", list(DEFAULT_MODULES))
    d.setdefault("active", None)
    d.setdefault("log", [])
    return d


def _save(d: dict) -> None:
    PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def canonical(name: str, modules: list[str]) -> str:
    """Map "hpc", "neural nets", "the project" onto a real module name; unknown names are kept as given."""
    q = name.strip().lower()
    if not q:
        return "General study"
    for m in modules:
        ml = m.lower()
        initials = "".join(w[0] for w in m.replace("-", " ").split() if w[0].isalpha() and w.lower() not in ("and", "of", "the")).lower()
        if q == ml or q == initials or q in ml or ml in q:
            return m
    words = {w for w in q.replace("-", " ").split() if len(w) > 2}
    best = max(modules, key=lambda m: len(words & set(m.lower().replace("-", " ").split())), default=None)
    if best and words & set(best.lower().replace("-", " ").split()):
        return best
    return name.strip().title()


def _focus_minutes(s: dict, elapsed_min: float) -> float:
    """Minutes actually spent focusing after `elapsed_min`, given blocks separated by breaks."""
    f, b, n = s["focus"], s["brk"], s["blocks"]
    total = 0.0
    for i in range(n):
        start = i * (f + b)
        total += max(0.0, min(elapsed_min, start + f) - start)
    return total


def _planned_end(s: dict) -> datetime:
    start = datetime.strptime(s["start"], FMT)
    return start + timedelta(minutes=(s["blocks"] - 1) * (s["focus"] + s["brk"]) + s["focus"])


def _finish(d: dict, s: dict, end: datetime, complete: bool) -> dict:
    start = datetime.strptime(s["start"], FMT)
    elapsed = (end - start).total_seconds() / 60
    mins = round(_focus_minutes(s, elapsed))
    entry = {"module": s["module"], "date": start.strftime("%Y-%m-%d"), "start": s["start"], "minutes": mins, "complete": complete}
    if mins > 0:
        d["log"].append(entry)
    d["active"] = None
    return entry


def _settle(d: dict) -> None:
    """A session nobody stopped is logged in full once its planned end has passed."""
    s = d["active"]
    if s and datetime.now() >= _planned_end(s):
        _finish(d, s, _planned_end(s), True)


def _ceil_minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0) + timedelta(minutes=1) if t.second or t.microsecond else t


def start(module: str, minutes: float = 25, break_minutes: float = 5, blocks: int = 1) -> dict:
    minutes, break_minutes, blocks = max(1, float(minutes)), max(0, float(break_minutes)), max(1, min(int(blocks), 12))
    with _lock:
        d = _load()
        _settle(d)
        if d["active"]:                                    # starting again means the last one is over
            _cancel_reminders(d["active"])
            _finish(d, d["active"], datetime.now(), False)
        mod = canonical(module, d["modules"])
        now = datetime.now().replace(microsecond=0)
        s = {"module": mod, "start": now.strftime(FMT), "focus": minutes, "brk": break_minutes, "blocks": blocks, "reminders": []}
        for i in range(blocks):
            block_start = now + timedelta(minutes=i * (minutes + break_minutes))
            block_end = block_start + timedelta(minutes=minutes)
            last = i == blocks - 1
            if blocks == 1:
                text = f"Your {minutes:g} minutes on {mod} are up. Well done."
            elif last:
                text = f"That's all {blocks} blocks of {mod} done. Well done."
            else:
                text = f"Block {i + 1} of {blocks} on {mod} is done. Take a {break_minutes:g} minute break."
            s["reminders"].append(rem.add(text, _ceil_minute(block_end))["id"])
            if not last and break_minutes:
                s["reminders"].append(rem.add(f"Break over. Back to {mod}, block {i + 2} of {blocks}.",
                                              _ceil_minute(block_end + timedelta(minutes=break_minutes)))["id"])
        d["active"] = s
        _save(d)
        return {**s, "ends": _planned_end(s).strftime("%H:%M")}


def _cancel_reminders(s: dict) -> None:
    for rid in s.get("reminders", []):
        rem.cancel(rid)


def stop() -> dict | None:
    with _lock:
        d = _load()
        _settle(d)
        s = d["active"]
        if not s:
            _save(d)
            return None
        _cancel_reminders(s)
        entry = _finish(d, s, datetime.now(), False)
        _save(d)
        return entry


def status() -> dict:
    with _lock:
        d = _load()
        _settle(d)
        _save(d)
        s = d["active"]
        if not s:
            return {"active": False, "today_minutes": _minutes_on(d, datetime.now().strftime("%Y-%m-%d"))}
        start_t = datetime.strptime(s["start"], FMT)
        elapsed = (datetime.now() - start_t).total_seconds() / 60
        return {"active": True, "module": s["module"], "started": start_t.strftime("%H:%M"), "focus_minutes_so_far": round(_focus_minutes(s, elapsed)),
                "ends": _planned_end(s).strftime("%H:%M"), "minutes_left": max(0, round((_planned_end(s) - datetime.now()).total_seconds() / 60)),
                "today_minutes": _minutes_on(d, datetime.now().strftime("%Y-%m-%d"))}


def _minutes_on(d: dict, date: str) -> int:
    return sum(e["minutes"] for e in d["log"] if e["date"] == date)


def summary(days: int = 7) -> dict:
    with _lock:
        d = _load()
        _settle(d)
        _save(d)
        today = datetime.now().date()
        since = today - timedelta(days=max(1, int(days)) - 1)
        rows = [e for e in d["log"] if datetime.strptime(e["date"], "%Y-%m-%d").date() >= since]
        by_module: dict[str, int] = {}
        by_day: dict[str, int] = {}
        for e in rows:
            by_module[e["module"]] = by_module.get(e["module"], 0) + e["minutes"]
            by_day[e["date"]] = by_day.get(e["date"], 0) + e["minutes"]
        return {"days": int(days), "total_minutes": sum(by_module.values()), "by_module": dict(sorted(by_module.items(), key=lambda kv: -kv[1])),
                "by_day": dict(sorted(by_day.items())), "sessions": len(rows), "today_minutes": by_day.get(today.strftime("%Y-%m-%d"), 0)}
