"""Push notifications to the phone via ntfy (free). Subscribe to the topic in the ntfy iOS app."""
from __future__ import annotations
import logging
import httpx

from .config import CONFIG

log = logging.getLogger("atlas.notify")


def notify_phone(message: str, title: str = "Atlas", priority: str = "default", tags: str | None = None) -> bool:
    topic = CONFIG.get("phone", {}).get("ntfy_topic")
    if not topic:
        log.info("ntfy topic not configured; skipping push: %s", message[:80])
        return False
    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = tags
    try:
        r = httpx.post(f"https://ntfy.sh/{topic}", content=message.encode("utf-8"), headers=headers, timeout=10)
        r.raise_for_status()
        return True
    except Exception as e:
        log.warning("ntfy push failed: %s", e)
        return False
