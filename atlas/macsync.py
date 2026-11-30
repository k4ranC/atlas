"""Keep the Desktop module folders (COMP3270, COMP3620, ...) on the MacBook in step with this laptop.

Changed files are zipped, served for a moment over Tailscale from this machine, and the Mac is told
(through its hands server) to fetch and unpack them. Nothing is ever deleted on the Mac, and a file
is only re-sent when it changed here since the last successful sync.
"""
from __future__ import annotations

import functools
import http.server
import json
import logging
import re
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import timedelta
from pathlib import Path

from .config import CONFIG, LOCAL_DATA

log = logging.getLogger("atlas.macsync")

STAMP = LOCAL_DATA / "mac_sync.json"
MODULE_DIR = re.compile(
    r"^(COMP\d{4}|High-performance Computing|Neural Networks and Deep Learning|Algorithms and Complexity|Individual Project)$")


def _desktop() -> Path:
    return Path.home() / "Desktop"


def _hands() -> dict | None:
    h = ((CONFIG.get("hands") or {}).get("mac")) or {}
    if not (h.get("host") and h.get("token")) or h.get("enabled") is False:
        return None
    return h


def _last_sync() -> float:
    try:
        return float(json.loads(STAMP.read_text(encoding="utf-8"))["at"])
    except Exception:
        return 0.0


def changed_files(since: float) -> list[Path]:
    out = []
    for d in sorted(_desktop().iterdir()) if _desktop().exists() else []:
        if d.is_dir() and MODULE_DIR.match(d.name):
            out += [p for p in d.rglob("*") if p.is_file() and p.stat().st_mtime > since]
    return out


def _tailscale_ip() -> str:
    return subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=15).stdout.split()[0]


async def sync(full: bool = False) -> str:
    """Send anything changed since the last sync. Returns a one-line result; "" when there was nothing to send."""
    h = _hands()
    if not h:
        return ""
    started = time.time()
    files = changed_files(0.0 if full else _last_sync())
    if not files:
        return ""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    desktop = _desktop()
    with tempfile.TemporaryDirectory(prefix="macsync_") as tmp:
        archive = Path(tmp) / "modules.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for p in files:
                z.write(p, p.relative_to(desktop).as_posix())
        ip = _tailscale_ip()
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a, **k):
                pass
        handler = functools.partial(Quiet, directory=tmp)
        server = http.server.ThreadingHTTPServer((ip, 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://{ip}:{server.server_address[1]}/modules.zip"
            cmd = (f'curl -sf -m 600 -o /tmp/atlas_modules.zip "{url}" && '
                   f'unzip -o -q /tmp/atlas_modules.zip -d ~/Desktop; rc=$?; rm -f /tmp/atlas_modules.zip; exit $rc')
            mcp_url = f"http://{h['host']}:{int(h.get('port') or 8766)}/mcp"
            async with streamablehttp_client(mcp_url, headers={"Authorization": f"Bearer {h['token']}"}) as (r, w, _):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    res = await session.call_tool("run_command", {"command": cmd, "timeout": 600},
                                                  read_timeout_seconds=timedelta(seconds=660))
            text = " ".join(getattr(c, "text", "") for c in res.content)
            if res.isError or re.search(r"exit(ed)?[ _]?(code|status)[: ]+[1-9]", text, re.I):
                log.warning("mac sync failed: %s", text[:200])
                return ""
        finally:
            server.shutdown()
            server.server_close()
    STAMP.write_text(json.dumps({"at": started}), encoding="utf-8")
    log.info("mac sync sent %d file(s)", len(files))
    return f"{len(files)} file(s) sent to the Mac"
