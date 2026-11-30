"""A team of agents on one goal: a lead splits it into roles, the workers run in parallel, the lead merges.

Each agent is a separate `claude -p` call (the same subscription login as the brain, never an API key).
Workers are read-and-research only: they can search the web and read files, not change anything.
Runs are kept (the last 30) in data/team_runs.json and shown on the desk's Team tab.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import time
import uuid

from .brain import _claude_command
from .bus import BUS
from .config import CONFIG, DATA

log = logging.getLogger("jarvis.team")
FILE = DATA / "team_runs.json"
MAX_WORKERS = 4
TOOLS = "WebSearch WebFetch Read Glob Grep"
RUNS: list[dict] = []
_tasks: set = set()


def _load() -> None:
    try:
        RUNS[:] = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        RUNS[:] = []
    for r in RUNS:                           # a restart killed anything that was mid-run
        if r["status"] == "running":
            r["status"] = "interrupted"
            for a in r["agents"]:
                if a["status"] in ("working", "waiting"):
                    a["status"] = "interrupted"


def _save() -> None:
    FILE.write_text(json.dumps(RUNS[-30:], indent=1), encoding="utf-8")
    BUS.emit({"type": "team"})


_load()


def list_all() -> list[dict]:
    return list(reversed(RUNS))


async def _claude(prompt: str, tools: str = TOOLS, timeout: float = 600, role: str = "worker") -> str:
    """role "lead" plans and writes the final answer (Fable: the open-ended judgment); "worker" does one
    well-scoped part (Sonnet). Both configurable under team: in config.yaml."""
    from .router import model_id
    cmd = _claude_command() + ["-p", "--no-session-persistence", "--output-format", "text", "--permission-mode", "default", "--allowedTools", tools]
    tcfg = CONFIG.get("team") or {}
    cmd += ["--model", model_id(tcfg.get("lead_model", "fable") if role == "lead" else tcfg.get("worker_model", "sonnet"))]
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE, env=env)
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("timed out")
    if proc.returncode:
        raise RuntimeError((err or out).decode("utf-8", "replace")[-300:])
    return out.decode("utf-8", "replace").strip()


async def _plan(goal: str) -> list[dict]:
    text = await _claude(
        f"You lead a small team of research agents. Goal: {goal}\n\nSplit it into 2 to {MAX_WORKERS} independent parts that "
        "can be worked on at the same time, each for a worker with a clear role (researcher, analyst, reviewer...). "
        'Reply with ONLY a JSON list like [{"role": "Researcher", "task": "one or two sentences"}].', tools="", role="lead")
    m = re.search(r"\[.*\]", text, re.S)
    plan = json.loads(m.group(0)) if m else []
    plan = [p for p in plan if isinstance(p, dict) and p.get("task")][:MAX_WORKERS]
    return plan or [{"role": "Researcher", "task": goal}]


async def _worker(run: dict, a: dict) -> None:
    a["status"] = "working"
    _save()
    try:
        a["output"] = await _claude(
            f"You are the {a['role']} on a team working towards this goal: {run['goal']}\n\nYour part: {a['task']}\n\n"
            "Do it properly (search the web or read files if useful), then report in under 250 words: findings first, "
            "then anything you could not verify. Plain prose, no preamble.")
        a["status"] = "done"
    except Exception as e:
        log.warning("team worker %s failed: %s", a["role"], e)
        a["status"], a["output"] = "failed", ""
    _save()


async def _run(run: dict) -> None:
    try:
        plan = await _plan(run["goal"])
        run["agents"] = [{"role": p.get("role") or "Worker", "task": p["task"], "status": "waiting", "output": ""} for p in plan]
        _save()
        await asyncio.gather(*(_worker(run, a) for a in run["agents"]))
        reports = "\n\n".join(f"{a['role']} ({a['task']}):\n{a['output']}" for a in run["agents"] if a["output"])
        if not reports:
            raise RuntimeError("no worker returned anything")
        run["result"] = await _claude(
            f"You lead a team. Goal: {run['goal']}\n\nYour workers reported:\n\n{reports}\n\n"
            "Merge this into one answer for the user: the answer first, then the key points, and flag where the workers "
            "disagreed or could not verify something. Under 300 words, plain prose.", tools="", role="lead")
        run["status"] = "done"
    except Exception as e:
        log.warning("team run failed: %s", e)
        run["status"] = "failed"
        run["result"] = "The team could not finish this one."
    run["finished"] = time.time()
    _save()
    if run["status"] == "done":
        BUS.emit({"type": "toast", "text": "TEAM DONE · " + run["goal"][:40].upper()})


def start(goal: str) -> dict:
    """Refuses rather than queues: a team is several agents' worth of usage, so there is a hard daily cap and one run at a time."""
    cap = int((CONFIG.get("team") or {}).get("max_runs_per_day", 3))
    midnight = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    if any(r["status"] == "running" for r in RUNS):
        raise RuntimeError("a team is already working; wait for it to finish")
    if sum(r["started"] >= midnight for r in RUNS) >= cap:
        raise RuntimeError(f"the daily limit of {cap} team runs has been reached")
    run = {"id": uuid.uuid4().hex[:8], "goal": goal.strip(), "status": "running", "agents": [], "result": "", "started": time.time()}
    RUNS.append(run)
    _save()
    t = asyncio.get_running_loop().create_task(_run(run))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return run
