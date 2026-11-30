"""Side ventures, listed in one place with where each one stands, and a way to publish one.

A venture is a small thing built to find out whether anyone wants it. Each carries a stage in the
same flow (spec, build, preview, test, publish), a status, a link once it is live, and the one
next action. Publishing puts the folder on GitHub Pages using the GitHub sign-in already saved on
this machine; nothing is sent anywhere except the files in that folder.
"""
from __future__ import annotations
import json
import logging
import re
import subprocess
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from .config import DATA

log = logging.getLogger("atlas.ventures")
PATH = DATA / "ventures.json"
_lock = threading.Lock()
STAGES = ("spec", "build", "preview", "test", "publish")
STATUSES = ("idea", "building", "testing", "live", "paused", "stopped")
# Everything here stays private: notes and trackers are for the owner, not the public page.
IGNORE = "*.md\n*.csv\n*.txt\n.DS_Store\n"


def _load() -> list[dict]:
    try:
        d = json.loads(PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    PATH.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-") or "venture"


def find(ref: str) -> dict | None:
    r = (ref or "").strip().lower()
    for v in _load():
        if r and (v["id"] == r or r in v["name"].lower()):
            return v
    return None


def add(name: str, summary: str = "", folder: str = "", status: str = "idea", stage: str = "spec",
        next_action: str = "", url: str = "", repo: str = "") -> dict:
    if status not in STATUSES:
        status = "idea"
    if stage not in STAGES:
        stage = "spec"
    v = {"id": uuid.uuid4().hex[:6], "name": name.strip(), "summary": summary.strip(), "folder": folder.strip(),
         "status": status, "stage": stage, "next_action": next_action.strip(), "url": url.strip(), "repo": repo.strip(),
         "metrics": {"asked": 0, "tried": 0, "trial": 0, "would_pay": 0},
         "created": datetime.now().strftime("%Y-%m-%d"), "updated": datetime.now().strftime("%Y-%m-%d")}
    with _lock:
        items = _load()
        items.append(v)
        _save(items)
    return v


def update(ref: str, **fields) -> dict | None:
    with _lock:
        items = _load()
        v = next((i for i in items if i["id"] == (ref or "").lower()), None) or \
            next((i for i in items if ref and ref.lower() in i["name"].lower()), None)
        if not v:
            return None
        for k, val in fields.items():
            if val in (None, ""):
                continue
            if k == "status" and val not in STATUSES:
                continue
            if k == "stage" and val not in STAGES:
                continue
            if k == "metrics" and isinstance(val, dict):
                v["metrics"].update({m: int(n) for m, n in val.items() if m in v["metrics"]})
            elif k in ("name", "summary", "folder", "status", "stage", "next_action", "url", "repo"):
                v[k] = val
        v["updated"] = datetime.now().strftime("%Y-%m-%d")
        _save(items)
        return v


def remove(ref: str) -> dict | None:
    with _lock:
        items = _load()
        v = next((i for i in items if i["id"] == (ref or "").lower()), None)
        if not v:
            return None
        _save([i for i in items if i is not v])
        return v


def list_all() -> list[dict]:
    order = {s: i for i, s in enumerate(STATUSES)}
    return sorted(_load(), key=lambda v: (order.get(v["status"], 9), v["name"].lower()))


# ------------------------------------------------------------------ publishing
def _git(folder: Path, *args: str, timeout: int = 90) -> str:
    r = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else "git failed")
    return r.stdout.strip()


def _credentials() -> tuple[str, str]:
    """The GitHub sign-in already saved on this machine. Never logged or returned."""
    r = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                       capture_output=True, text=True, timeout=30)
    kv = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
    if not kv.get("password"):
        raise RuntimeError("no saved GitHub sign-in on this machine")
    return kv.get("username", ""), kv["password"]


def _api(method: str, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request("https://api.github.com" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "User-Agent": "atlas"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def publish(ref: str) -> dict:
    """Put the venture's folder on GitHub Pages and record the link. Returns the venture, or raises."""
    v = find(ref)
    if not v:
        raise RuntimeError("no such venture")
    folder = Path(v["folder"]).expanduser()
    if not (folder / "index.html").is_file():
        raise RuntimeError("the folder has no index.html to publish")
    user, token = _credentials()
    repo = v["repo"].split("/")[-1] or _slug(v["name"])
    code, body = _api("POST", "/user/repos", token,
                      {"name": repo, "description": (v["summary"] or v["name"])[:200], "private": False})
    if code not in (201, 422):                       # 422 means it already exists, which is fine
        raise RuntimeError(f"GitHub would not create the repository ({code})")
    if not (folder / ".gitignore").exists():
        (folder / ".gitignore").write_text(IGNORE, encoding="utf-8")
    if not (folder / ".git").exists():
        _git(folder, "init", "-q", "-b", "main")
    _git(folder, "config", "user.name", user or "atlas")
    _git(folder, "config", "user.email", f"{user or 'atlas'}@users.noreply.github.com")
    _git(folder, "add", "-A")
    if _git(folder, "status", "--porcelain"):
        _git(folder, "commit", "-q", "-m", f"Publish {v['name']}")
    remote = f"https://github.com/{user}/{repo}.git"
    if "origin" in _git(folder, "remote"):
        _git(folder, "remote", "set-url", "origin", remote)
    else:
        _git(folder, "remote", "add", "origin", remote)
    _git(folder, "push", "-q", "-u", "origin", "main", timeout=180)
    _api("POST", f"/repos/{user}/{repo}/pages", token, {"source": {"branch": "main", "path": "/"}})
    url = f"https://{user.lower()}.github.io/{repo}/"
    return update(v["id"], url=url, repo=f"{user}/{repo}", status="live" if v["status"] != "testing" else "testing",
                  stage="publish")
