"""The phone's screen: an iPhone Shortcut posts a screenshot and Atlas can look at the latest one."""
from __future__ import annotations
import io
import logging

from PIL import Image, ImageDraw, UnidentifiedImageError

from .config import DATA

log = logging.getLogger("atlas.phonescreen")
DIR = DATA / "phone"
LATEST = DIR / "latest.jpg"
MAX_SIDE = 2000


def save(raw: bytes) -> tuple[bool, str]:
    """Store the newest screenshot from the phone, shrunk so it stays cheap to look at."""
    if not raw:
        return False, "no image in the request"
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError):
        return False, "that image format isn't readable; add a Convert Image to JPEG step"
    img = img.convert("RGB")
    if max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    DIR.mkdir(exist_ok=True)
    img.save(LATEST, "JPEG", quality=88)
    log.info("phone screenshot saved (%dx%d)", *img.size)
    return True, f"saved {img.width}x{img.height}"


def latest(max_width: int = 900) -> bytes:
    """The newest screenshot as JPEG bytes. With none yet, a card saying so, so the caller can still read it."""
    if not LATEST.exists():
        img = Image.new("RGB", (640, 160), (30, 30, 30))
        ImageDraw.Draw(img).text((20, 70), "No phone screenshot has been shared yet. Ask the user to run the 'Atlas: look at this' Shortcut.", fill=(255, 255, 255))
    else:
        img = Image.open(LATEST)
        if img.width > max_width:
            img = img.resize((max_width, int(img.height * max_width / img.width)), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()
