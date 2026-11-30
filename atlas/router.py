"""Picks which Claude model handles a request. Four tiers, cheapest that will do the job well:

- Haiku 5.5: high-volume, low-complexity. Chit-chat, yes/no, the time, short summaries and sorting.
- Sonnet 5.5: well-scoped and quick. One clear action: open an app, set a reminder, a specific fix.
- Opus 5.5: the daily driver. Anything multi-step or judgment-heavy: mail across accounts, research,
  drafting, planning, code, driving apps by screenshot, the scheduled checks.
- Fable 5.2: ambitious and open-ended, where judgment is everything: redesigns, architecture,
  long-range strategy. Kept for that, because it costs about twice Opus.

If Opus falls short, the brain raises effort before anyone reaches for a bigger model (see EFFORT).
The user can override by voice: "use opus", "switch to haiku", "use fable for this", "auto mode".
"""
from __future__ import annotations
import re
from dataclasses import dataclass

from .config import CONFIG

_B = CONFIG.get("brain", {})
TIERS = ("haiku", "sonnet", "opus", "fable")             # cheapest first: the brain uses the order
CACHE_WARM_SECONDS = float(_B.get("cache_warm_seconds", 300))   # how long a model's prompt cache stays worth keeping
# Exact model IDs, so "opus" means Opus 5.5 until he changes it here, not whatever the CLI's alias points at.
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
          "fable": "claude-fable-5-2", **(_B.get("models") or {})}

AMBITIOUS = re.compile(r"""\b(
    architect(ure)?|redesign|re-?architect|overhaul|rebuild|from\s+scratch|migrat(e|ion)|restructure|
    design\s+(a|the|my)\s+(system|app|architecture|pipeline)|long[-\s]term\s+(plan|strategy)|strategy\s+for|
    whole\s+(project|codebase|system)|end[-\s]to[-\s]end|high[-\s]stakes
)\b""", re.I | re.X)

LIGHT = re.compile(r"""^\s*(
    (hey\s+)?atlas[,.!]?\s*)?(
    hi|hello|hey|thanks?|thank\s+you|cheers|good\s+(morning|evening|night)|bye|
    what('s|\s+is)\s+the\s+(time|date)|what\s+time.*|
    (summari[sz]e|tl;?dr|classify|categori[sz]e|sort)\s+(this|that|it)\b.*|
    (yes|no|ok|okay|sure|go\s+ahead|send\s+it|do\s+it|cancel|stop|never\s*mind)[.!]?
    )\s*[.!?]?\s*$""", re.I | re.X)

# "That's not good enough": answer again, thinking harder, before ever changing model.
EFFORT = re.compile(r"""\b(try\s+(again\s+)?harder|think\s+(harder|more|it\s+through)|not\s+good\s+enough|
    that'?s\s+(wrong|not\s+right)|do\s+(it\s+)?better|be\s+more\s+(careful|thorough)|dig\s+deeper)\b""", re.I | re.X)

SMART_WORDS = re.compile(r"""\b(
    all\s+my|every|across|each\s+of\s+my|triage|inbox(es)?|catch\s+me\s+up|summari[sz]e|brief(ing)?|prep(are)?|plan(ning)?|
    research|look\s+(in)?to|find\s+out|investigate|compare|analy[sz]e|review|audit|
    draft|write|compose|essay|report|reply\s+to|respond\s+to|rewrite|edit|proofread|translate|
    code|script|program|debug|fix|error|bug|refactor|spreadsheet|excel|csv|
    screen|what\s+am\s+i\s+looking\s+at|help\s+me\s+with|walk\s+me\s+through|explain|why|how\s+do(es)?|
    book|schedule\s+a\s+meeting|organi[sz]e|figure\s+out|work\s+out|decide|recommend|should\s+i|best\s+way|
    and\s+then|after\s+that
)\b""", re.I | re.X)

FAST_ONLY = re.compile(r"""^\s*(
    (hey\s+)?atlas[,.!]?\s*)?(
    hi|hello|hey|thanks?|thank\s+you|cheers|good\s+(morning|evening|night)|bye|
    what('s|\s+is)\s+the\s+(time|date|weather)|what\s+time|
    (open|launch|start|close|play|pause|mute|unmute)\s+\S+.*|
    (set|turn)\s+(the\s+)?volume.*|lock\s+(the\s+)?(screen|laptop|computer)|
    remind\s+me.*|what('s|\s+is)\s+on\s+(today|tomorrow|my\s+calendar).*|
    (yes|no|ok|okay|sure|go\s+ahead|send\s+it|do\s+it|cancel|stop|never\s*mind)[.!]?
    )\s*[.!?]?\s*$""", re.I | re.X)

OVERRIDE = re.compile(r"""\b(?:
    (?:use|switch\s+to|go\s+to|change\s+to|back\s+to|set\s+(?:the\s+)?model\s+to|(?P<ask>ask))\s+(?:using\s+)?(?P<m>haiku|sonnet|opus|fable|gemini|google|auto(?:matic)?)(?:\s+mode)?
  | (?P<m2>auto(?:matic)?)\s+(?:mode|routing)
)\b(?P<once>\s+(?:for|on)\s+this\b)?""", re.I | re.X)

# Gemini is not a Claude model, so it cannot be set with set_model; the brain has to route the
# whole turn elsewhere. The router's job is only to say so.
GEMINI = "gemini"


@dataclass
class Choice:
    model: str
    reason: str
    new_mode: str | None = None      # persistent mode change requested by the user
    strip: str | None = None         # the override phrase, removed from the prompt if it was the whole request
    effort: str | None = None        # "high" when he says the last answer was not good enough


def choose(text: str, mode: str = "auto", allow_override: bool = True) -> Choice:
    t = text.strip()
    m = OVERRIDE.search(t) if allow_override else None
    if m:
        target = (m.group("m") or m.group("m2")).lower()
        target = "auto" if target.startswith("auto") else target
        target = GEMINI if target in ("gemini", "google") else target
        # "ask Gemini what it thinks" is one question, not a decision to live there; only "use"
        # and "switch to" move him for good.
        once = bool(m.group("once") or m.group("ask"))
        rest = (t[: m.start()] + t[m.end():]).strip(" ,.")
        if target == "auto":
            return Choice(model=_auto(rest or t), reason="auto mode", new_mode="auto", strip=m.group(0) if not rest else None)
        return Choice(model=target, reason=f"you asked for {target}", new_mode=None if once else target,
                      strip=m.group(0) if not rest else None)
    effort = "high" if EFFORT.search(t) else None
    if mode in TIERS or mode == GEMINI:
        return Choice(model=mode, reason=f"{mode} mode", effort=effort)
    model = _auto(t)
    if effort and model in ("haiku", "sonnet"):
        model = "opus"               # a retry on a weak answer gets the daily driver at least
    return Choice(model=model, reason="auto", effort=effort)


def _auto(t: str) -> str:
    if t.startswith("[TRIAGE]"):
        return "sonnet"              # well-scoped: read the ticked mails, draft one reply each
    if t.startswith("[PROACTIVE]"):
        return "opus"                # sweeps and checks drive a browser and judge what matters
    if AMBITIOUS.search(t):
        return "fable"
    if LIGHT.match(t):
        return "haiku"
    if FAST_ONLY.match(t):
        return "sonnet"
    if len(t.split()) > 35 or SMART_WORDS.search(t) or t.count(" and ") >= 2:
        return "opus"
    return "sonnet"


def model_id(tier: str) -> str:
    """The exact model ID behind a tier name (anything unknown passes through unchanged)."""
    return MODELS.get(tier, tier)
