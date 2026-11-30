"""WhatsApp Desktop automation. Uses the whatsapp:// URI to open a chat, then types the message."""
from __future__ import annotations
import logging
import re
import time
import urllib.parse
from pathlib import Path

import yaml

from ..config import DATA
from . import desktop

log = logging.getLogger("atlas.whatsapp")
CONTACTS = DATA / "contacts.yaml"


def contacts() -> dict[str, str]:
    if not CONTACTS.exists():
        CONTACTS.write_text("# name: phone in international format, digits only\n# mum: \"6591234567\"\n", encoding="utf-8")
        return {}
    return {str(k).lower(): str(v) for k, v in (yaml.safe_load(CONTACTS.read_text(encoding="utf-8")) or {}).items()}


def resolve(contact: str) -> str | None:
    c = contact.strip()
    digits = re.sub(r"\D", "", c)
    if c.startswith("+") or (digits and len(digits) >= 8 and digits == c.replace(" ", "").lstrip("+")):
        return digits
    book = contacts()
    if c.lower() in book:
        return re.sub(r"\D", "", book[c.lower()])
    for name, num in book.items():
        if c.lower() in name or name in c.lower():
            return re.sub(r"\D", "", num)
    return None


def _focus() -> bool:
    for _ in range(20):
        if desktop.focus_window("WhatsApp"):
            return True
        time.sleep(0.25)
    return False


def open_chat(contact: str, prefill: str = "") -> str:
    phone = resolve(contact)
    if phone:
        uri = f"whatsapp://send?phone={phone}&text={urllib.parse.quote(prefill)}"
        desktop.open_app(uri)
        time.sleep(2.0)
        if not _focus():
            return "WhatsApp window did not appear"
        time.sleep(1.0)
        return f"opened chat with {contact} ({phone})"
    # No number known: open WhatsApp and search by name.
    desktop.open_app("WhatsApp")
    time.sleep(1.5)
    if not _focus():
        return "WhatsApp window did not appear"
    desktop.hotkey(desktop.mod_key(), "f")
    time.sleep(0.4)
    desktop.hotkey(desktop.mod_key(), "a")
    desktop.type_text(contact)
    time.sleep(1.2)
    desktop.press("down")
    desktop.press("enter")
    time.sleep(0.8)
    if prefill:
        desktop.type_text(prefill)
    return f"opened chat search for '{contact}' (no saved number; verify the right chat is open with a screenshot)"


def send_message(contact: str, text: str) -> str:
    res = open_chat(contact, prefill=text)
    if "did not appear" in res:
        return res
    phone = resolve(contact)
    if not phone:
        # search flow already typed the text; message box should be focused
        pass
    time.sleep(0.4)
    desktop.press("enter")
    time.sleep(0.5)
    return f"sent to {contact}: {text[:80]}"


def read_chat_screenshot(contact: str) -> bytes:
    open_chat(contact)
    time.sleep(0.6)
    return desktop.screenshot_png(1400)
