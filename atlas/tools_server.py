"""MCP server that gives Claude Code its Atlas tools (desktop, WhatsApp, mail, calendars, reminders, UI).

Spawned by Claude Code over stdio (see mcp.json). Talks back to the running Atlas
process over HTTP for anything that must happen in the main process (speaking, UI).
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

from .config import CONFIG, DATA, to_machine, from_machine, now_here
from .integrations import desktop, weather, calendars
from . import reminders as rem
from . import study
from . import student
from . import nav
from . import planner
from . import ventures

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("atlas.tools")

mcp = FastMCP("atlas")
PORT = int(os.environ.get("ATLAS_PORT") or CONFIG["server"]["port"])
BASE = f"http://127.0.0.1:{PORT}/api/internal"
ACC = CONFIG.get("accounts", {})


TOOL_TIMEOUT = float(os.environ.get("ATLAS_TOOL_TIMEOUT") or 90)


async def _run(fn, *a, timeout: float | None = None, **kw):
    """Run a blocking integration call off the loop, with a hard timeout so a stuck call returns an error
    to Claude instead of freezing the whole conversation."""
    try:
        return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, partial(fn, *a, **kw)), timeout or TOOL_TIMEOUT)
    except asyncio.TimeoutError:
        raise RuntimeError(f"{getattr(fn, '__name__', 'tool')} timed out after {timeout or TOOL_TIMEOUT:.0f}s")


def _post(path: str, **payload) -> str:
    try:
        r = httpx.post(f"{BASE}/{path}", json=payload, timeout=10)
        return r.text
    except Exception as e:
        return f"atlas core unreachable: {e}"


def _dt(s: str) -> datetime:
    s = s.strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return datetime.fromisoformat(s)


def _when(s: str) -> datetime:
    """A time he gave in his own zone, as laptop time for the scheduler (they differ when he travels)."""
    return to_machine(_dt(s))


# What a card button may do. Listed here as well as on the server so a typo comes back as a
# dropped button rather than as a button that does nothing when it is pressed.
CARD_DOES = ("habit_done", "habit_later", "follow_up_done", "log_contact", "deadline_done", "cancel_reminder")


def _clean_actions(actions) -> list[dict]:
    """Keep only well-formed buttons naming a permitted action."""
    if isinstance(actions, str):
        try:
            actions = json.loads(actions)
        except Exception:
            return []
    out = []
    for a in (actions or [])[:4]:
        if not isinstance(a, dict):
            continue
        verb = str(a.get("do", "")).strip()
        if verb not in CARD_DOES:
            log.info("dropping card button %r: not a permitted action", verb)
            continue
        out.append({"label": str(a.get("label") or verb.replace("_", " ").title())[:22],
                    "do": verb, "arg": str(a.get("arg", ""))[:80],
                    "done": str(a.get("done") or "Done")[:22],
                    "removes": bool(a.get("removes", True)),
                    "style": "danger" if a.get("style") == "danger" else ""})
    return out


def _stage_message(kind: str, to: str, body: str, subject: str = "", cc: str = "", account: str = "") -> str:
    """Hand an outbound message to the core to be shown for approval, rather than sending it.

    Everything outbound goes through here. The tool server runs in a separate process from the
    core, so it posts the draft over the internal API and the core owns the actual sending.
    """
    if not (to or "").strip() or not (body or "").strip():
        return "I need both who it is going to and what it says"
    return _post("draft", kind=kind, to=to, body=body, subject=subject, cc=cc, account=account)


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False, indent=1, default=str)


def _strs(v) -> list[str]:
    """Card bullets/facts, however Claude sent them: a list, a {"Label": "value"} mapping, or one string."""
    if isinstance(v, dict):
        return [f"{k}: {x}" for k, x in v.items()]
    if isinstance(v, str):
        return [v] if v.strip() else []
    return [str(x) for x in (v or [])]


def _rows(v) -> list[dict]:
    """List rows, however Claude sent them: dicts, a {"Label": "value"} mapping, plain strings, or a single row.
    Rows also carry their title under whatever key Claude chose, so a row is only dropped when it has no text at all."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except json.JSONDecodeError:
            v = [v] if v.strip() else []
    if isinstance(v, dict):
        v = [v] if v.get("title") else [{"title": k, "sub": x} for k, x in v.items()]
    out = []
    for it in (v or [])[:12]:
        if not isinstance(it, dict):
            it = {"title": it}
        title = it.get("title") or it.get("name") or it.get("label") or it.get("text") or ""
        if not str(title).strip():
            continue
        out.append({"title": str(title)[:120], "sub": str(it.get("sub") or it.get("subtitle") or "")[:200],
                    "meta": str(it.get("meta", ""))[:60], "status": str(it.get("status", ""))[:30]})
    return out


def _table(columns, rows) -> tuple[list[str], list[list[str]]]:
    """A table, however Claude sent it: rows as lists of cells, as dicts keyed by column, or as a
    {"Label": "value"} mapping, with the headers taken from the rows when it did not send any."""
    if isinstance(columns, str):
        try:
            columns = json.loads(columns)
        except json.JSONDecodeError:
            columns = columns.split(",")
    cols = [str(c).strip() for c in (columns or []) if str(c).strip()]
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except json.JSONDecodeError:
            rows = []
    if isinstance(rows, dict):
        rows = [[k, v] for k, v in rows.items()]
    items = list(rows or [])[:20]
    if not cols:
        keyed = next((r for r in items if isinstance(r, dict)), None)
        width = max((len(r) for r in items if isinstance(r, (list, tuple))), default=0)
        cols = [str(k) for k in keyed] if keyed else [""] * width
    out = []
    for it in items:
        if isinstance(it, dict):
            low = {str(k).strip().lower(): v for k, v in it.items()}
            cells = [it[c] if c in it else low.get(c.lower(), "") for c in cols]
        elif isinstance(it, (list, tuple)):
            cells = list(it)
        else:
            cells = [it]
        cells = [str(c) for c in cells][:len(cols) or None]
        out.append(cells + [""] * (len(cols) - len(cells)))
    return cols, out


# ============================================================== UI + voice
@mcp.tool()
def set_headline(text: str = "", subtitle: str = "") -> str:
    """Set the big headline on your screen (e.g. "Meeting Prep — Brady Spear"). Keep it under 6 words."""
    return _post("headline", text=text, sub=subtitle)


@mcp.tool()
def show_card(card_id: str = "card", kicker: str = "", title: str = "", subtitle: str = "", highlight: str = "",
              lines: list[Any] | dict[str, Any] | str = [], facts: list[Any] | dict[str, Any] | str = [],
              footer: str = "", icon: str = "note", kind: str = "",
              actions: list[dict] | str = []) -> str:
    """Put a structured information card in the Intelligence panel so the user can READ the data instead of listening.
    Use it for every substantive answer (a meeting, the weather, a reminder you set, a document, a decision).
    card_id: stable id ("next_meeting", "weather", "reminder_call_mum") so updates replace instead of piling up.
    kicker: small uppercase label ("NEXT UP", "WEATHER", "REMINDER SET"). title: the main line. subtitle: who/where/source.
    highlight: one big line, e.g. a time range "9:30 – 11:00 pm" or "31°C, rain at 4 pm".
    lines: short bullet lines of detail. facts: "Label: value" pairs shown as a grid ("Location: Zoom", "Attendees: Brady, Shabbir").
    footer: small note at the bottom ("2 sources reviewed"). icon: calendar|mail|weather|reminder|doc|task|whatsapp|note|search|bulb|alert|video|person|clock|pin.
    kind: "" or "alert" (amber accent for things needing attention)."""
    return _post("card", id=card_id or "card", kicker=kicker or "note", title=title or subtitle or highlight or "Note",
                 subtitle=subtitle, highlight=highlight, lines=_strs(lines),
                 facts=_strs(facts), footer=footer, icon=icon, kind=kind, actions=_clean_actions(actions))


@mcp.tool()
def show_list(card_id: str = "list", kicker: str = "", title: str = "",
              items: list[Any] | dict[str, Any] | str = [], footer: str = "", icon: str = "mail", kind: str = "",
              list_id: str = "", actions: list[dict] | str = []) -> str:
    """Put a list card in the Intelligence panel: emails, calendar events, reminders, files, search results.
    card_id (list_id is accepted too): stable id ("inbox_gmail") so updates replace instead of piling up.
    items: up to ~8 dicts with keys title (required), sub (one-line gist), meta (small right-aligned text like "Sep 17, 9:17 AM" or "kns"),
    status (short tag like "needs reply", "unread", "done"; words like urgent/action make it amber).
    Example item: {"title": "Re: Saw you on YouTube", "sub": "Following up on whether the offer was useful.", "meta": "Itai · Sep 17, 7:10 AM", "status": "needs reply"}."""
    return _post("card", id=list_id or card_id or "list", kicker=kicker or "list", title=title or "Details",
                 items=_rows(items), footer=footer, icon=icon, kind=kind, actions=_clean_actions(actions))


@mcp.tool()
def remove_card(card_id: str) -> str:
    """Remove a card from the Intelligence panel."""
    return _post("card", id=card_id, remove=True)


@mcp.tool()
def speak(text: str = "") -> str:
    """Say something out loud right now, mid-task (e.g. "One moment, checking your calendar."). Your final answer is spoken automatically, so use this only for progress updates on long tasks."""
    if not text.strip():
        return "Nothing to say."
    return _post("speak", text=text)


@mcp.tool()
def notify_phone(message: str, title: str = "Atlas", urgent: bool = False) -> str:
    """Send a push notification to the user's iPhone. Use for anything they need to see when away from the laptop."""
    return _post("notify", text=message, title=title, priority="high" if urgent else "default")


# ============================================================== reminders
@mcp.tool()
def schedule_reminder(text: str = "", when: str = "", repeat: str = "", message: str = "") -> str:
    """Schedule something you will say out loud (and push to the phone) at a time.
    when: local time as "YYYY-MM-DDTHH:MM". repeat: "" | "daily" | "weekdays" | "weekly"."""
    text = text or message  # message is accepted as an alias
    if not text.strip() or not when.strip():
        return "pass the reminder's text and when"
    item = rem.add(text, _when(when), repeat or None)
    return f"reminder {item['id']} set for {when.strip()} his time" + (f" ({repeat})" if repeat else "")


@mcp.tool()
def list_reminders() -> str:
    """List your scheduled spoken reminders."""
    return _j(rem.list_all()) or "no reminders"


@mcp.tool()
def cancel_reminder(reminder_id_or_prefix: str = "", reminder_id: str = "", id: str = "",
                    text: str = "", prefix: str = "") -> str:
    """Cancel a scheduled reminder by id (or the start of its text)."""
    target = reminder_id_or_prefix or reminder_id or id or text or prefix
    if not target.strip():
        return "nothing to cancel: pass the reminder id or the start of its text"
    return "cancelled" if rem.cancel(target) else "no matching reminder"


# ============================================================== daily habits
@mcp.tool()
def add_habit(name: str, text: str, at: str = "wake") -> str:
    """Start nudging the user about a daily habit (e.g. name "exercise", text "ten-minute morning circuit").
    You ask once a day: at="wake" (the default) waits until the user is up, whatever time that is; or pass a fixed
    24h "HH:MM". If it isn't done, or the user says later, it asks again when they are next home. Starts tomorrow."""
    from . import habits
    try:
        h = habits.add(name, text, at)
    except ValueError:
        return f'{at!r} is not a time: use "wake" or 24-hour "HH:MM"'
    return f"habit {h['name']} set for {h['at']} daily, starting tomorrow"


@mcp.tool()
def habit_done(name: str) -> str:
    """The user says they have done a habit you nudged them about (or is doing it now). Stops today's nagging."""
    from . import habits
    return "marked done for today" if habits.mark_done(name) else "no such habit"


@mcp.tool()
def habit_later(name: str) -> str:
    """The user says no or later to a habit nudge: you remind them once more when they are next home
    (or from 6 pm if they are already home)."""
    from . import habits
    return "will remind when home" if habits.defer_until_home(name) else "no such habit"


@mcp.tool()
def list_habits() -> str:
    """Every daily habit you are nudging about, when each is asked, and whether today's is done."""
    from . import habits
    today = datetime.now().strftime("%Y-%m-%d")
    return _j([{"name": h["name"], "what": h["text"], "when": h["at"],
                "done_today": h.get("done") == today,
                "owed_when_home": bool(h.get("pending_home"))} for h in habits.list_all()])


@mcp.tool()
def remove_habit(name: str) -> str:
    """Stop nudging about a habit for good."""
    from . import habits
    return "removed" if habits.remove(name) else "no such habit"


# ============================================================== watching for things to happen
@mcp.tool()
def watch_for(kind: str, match: str, say: str = "", account: str = "") -> str:
    """Tell him when something happens, without him having to ask.

    "Let me know when my professor emails" -> watch_for("mail", "professor@university.edu").
    "Tell me if a new lecture appears" -> watch_for("calendar", "LEC").
    kind: mail | calendar. match: any part of a sender, subject, or event title; wrap it in
    slashes for a regular expression. say: exactly what to tell him, if the default is not right.
    account: limit a mail rule to one account. Nothing that already exists will fire: the rule is
    about what happens next."""
    from . import watch
    return watch.add(kind, match, say, account)[1]


@mcp.tool()
def watching() -> str:
    """Everything he has asked to be told about, and how often each has fired."""
    from . import watch
    return _j(watch.all_rules())


@mcp.tool()
def stop_watching(which: str) -> str:
    """Stop a rule, by its id or by part of what it was looking for."""
    from . import watch
    return "stopped" if watch.remove(which) else "no rule matching that"


# ============================================================== tables and a day at a glance
@mcp.tool()
def show_table(card_id: str = "table", title: str = "", columns: list[Any] | str = [],
               rows: list[Any] | dict[str, Any] | str = [], kicker: str = "table", footer: str = "") -> str:
    """Put real tabular data on screen: spending, marks, a comparison, anything with columns.

    Far better than reading numbers aloud or cramming them into a list card. columns: the headers.
    rows: a list of rows, each a list of cells in the same order (dicts keyed by column work too).
    Keep it under about 12 rows; summarise rather than paginate."""
    cols, clean = _table(columns, rows)
    if not clean:
        return "give me the rows: a list of rows, each a list of cells matching the columns"
    return _post("card", id=card_id or "table", kicker=kicker or "table", title=title or "Table",
                 footer=footer, icon="doc", table={"columns": cols, "rows": clean})


@mcp.tool()
def show_day(card_id: str = "day", title: str = "Today", items: list[dict] = [], footer: str = "") -> str:
    """Draw a day as a column to scale, so the gaps are visible rather than implied.

    Use it for "what does my day look like" instead of listing times. items: dicts with start and
    end as "HH:MM", a title, and optionally where. Hours are drawn from an hour before the first
    thing to an hour after the last."""
    clean = []
    for it in (items or [])[:14]:
        if isinstance(it, dict) and it.get("start"):
            clean.append({"start": str(it["start"])[:5], "end": str(it.get("end", ""))[:5],
                          "title": str(it.get("title", ""))[:70], "where": str(it.get("where", ""))[:40]})
    if not clean:
        return "give me at least one item with a start time"
    return _post("card", id=card_id, kicker="schedule", title=title, footer=footer, icon="calendar",
                 schedule={"items": clean})


# ============================================================== the Claude allowance
# ============================================================== maps and media on screen
@mcp.tool()
async def show_route(origin: str, destination: str, mode: str = "drive", card_id: str = "route",
                     title: str = "", arrive_by: str = "") -> str:
    """The whole answer to "how do I get to X": a real map with the route on it, the time it
    takes, and the turn-by-turn directions, all in one card.

    Use this rather than building a route card by hand -- doing it yourself gives him directions
    with no map. "How far is school", "how long to get to Sam's", "which way to the station",
    "what's the route to my next class" are all this.

    origin: a saved place name, a street address, or "here" for where his phone last was.
    mode: drive | walk | cycle. Walking and cycling times are estimated from the distance.
    title: what the card should be called ("Route to class"); defaults to "A to B".
    arrive_by: "HH:MM" if he needs to be there by a time, which adds a "leave by" line.

    Speak the distance and the time, and the leave-by time if there is one. Do not read the
    directions out: they are on screen, and nobody can hold six turns in their head."""
    from . import maps
    r = await _run(maps.route, origin, destination, mode, timeout=45)
    if r.get("error") and not r.get("from"):
        return r["error"]
    if r.get("from") and r.get("to"):
        facts = [f"Mode: {maps._say_mode(r.get('mode', 'driving')).title()}"]
        if arrive_by:
            try:
                target = _dt(arrive_by) if len(arrive_by) > 5 else datetime.combine(
                    datetime.now().date(), datetime.strptime(arrive_by, "%H:%M").time())
                leave = target - timedelta(minutes=float(r.get("minutes") or 0))
                facts.insert(0, f"Leave by: {leave.strftime('%-I:%M %p' if os.name != 'nt' else '%#I:%M %p')}")
                r["leave_by"] = leave.strftime("%H:%M")
            except Exception:
                log.debug("could not work out a leave-by time from %r", arrive_by, exc_info=True)
        _post("card", id=card_id, kind="map", kicker="route", icon="pin",
              title=title or f"{r['from']['label']} to {r['to']['label']}",
              highlight=r.get("spoken", ""),
              lines=r.get("directions", []), facts=facts,
              footer=r.get("timing", ""),
              map={"points": [{"lat": r["from"]["lat"], "lon": r["from"]["lon"], "label": r["from"]["label"]},
                              {"lat": r["to"]["lat"], "lon": r["to"]["lon"], "label": r["to"]["label"]}],
                   "line": r.get("line", [])})
    return _j(r)


@mcp.tool()
async def show_place(name: str, note: str = "", card_id: str = "place") -> str:
    """Put a single place on a map in the Intelligence panel: "where is the library", "show me
    Sam's on a map". Use show_route when he wants distance or directions instead."""
    from . import maps
    r = await _run(maps.resolve, name, timeout=30)
    if not r:
        return f"I couldn't find {name!r}"
    _post("card", id=card_id, kind="map", kicker="place", icon="pin", title=r["label"],
          highlight=note, footer=f"from {r['source']}",
          map={"points": [{"lat": r["lat"], "lon": r["lon"], "label": r["label"]}], "line": []})
    return _j(r)


@mcp.tool()
def show_media(path_or_url: str, caption: str = "", card_id: str = "media", title: str = "") -> str:
    """Show a photo or a video in the Intelligence panel, so he can actually look at it.

    Use for a picture he attached, a frame you captured from his screen, or an image on the web.
    A local file path is served to the page automatically; an http(s) URL is used as-is. For a
    video, only local files play; link to the page instead if it is on the web."""
    return _post("card", id=card_id, kind="media", kicker="", title=title, highlight=caption,
                 media={"src": path_or_url})


# ============================================================== staying in touch
@mcp.tool()
def keep_in_touch(name: str, every_days: int = 21) -> str:
    """Start watching a relationship, so you notice when it has been too long since they spoke.
    every_days: how long may pass before it is worth mentioning ("every couple of weeks" = 14).
    The clock starts today, so the first nudge is a full cadence away, not immediate."""
    from . import network
    return network.set_cadence(name, every_days)[1]


@mcp.tool()
def log_contact(name: str, how: str = "") -> str:
    """Record that the user has been in touch with someone, which resets their cadence clock.
    Call this whenever they mention having spoken to a person ("I called Kevin", "just had lunch
    with Priya"), and after you send a message or email to someone on their behalf.
    how: "call", "text", "email", "in person"."""
    from . import network
    return network.log_contact(name, how)[1]


@mcp.tool()
def remind_me_about(name: str, what: str, when: str = "") -> str:
    """File something the user wants to ask or tell a person the next time it comes up.
    "Ask Richard if he's free for dinner" -> remind_me_about("Richard", "ask if he's free for dinner").
    when: optional "YYYY-MM-DD" to hold it until then ("ask Jack how the conference went" -> the day
    it ends). Just say you have noted it; do not read the whole thing back."""
    from . import network
    due = _dt(when) if when else None
    return network.add_follow_up(name, what, due)[1]


@mcp.tool()
def follow_ups(name: str = "") -> str:
    """What the user still owes people: everything outstanding, or just for one person."""
    from . import network
    return _j(network.open_follow_ups(name))


@mcp.tool()
def follow_up_done(which: str) -> str:
    """Tick off a follow-up once they have done it. Matches on the person's name, the text, or its
    id. Also counts as contact, so their cadence clock resets."""
    from . import network
    return network.complete(which)[1]


@mcp.tool()
def network_status() -> str:
    """Where every watched relationship stands: how long since contact, and what is outstanding.
    Use for "who haven't I spoken to in a while". Show it as a list card."""
    from . import network
    return _j(network.standing())


@mcp.tool()
def stop_watching_person(name: str) -> str:
    """Stop nudging about a relationship, keeping who they are on file."""
    from . import network
    return "no longer watching" if network.stop_watching(name) else "was not watching them"


# ============================================================== places (for a user who travels)
@mcp.tool()
def save_place(name: str, kind: str = "home") -> str:
    """Name the place the user is in right now, e.g. save_place("Grandma's") when they say
    "set this location to home". kind: "home" for somewhere they stay, else "work" or "other".
    Uses the last location their phone reported, so if that's missing tell them to run the
    "Atlas: save this place" Shortcut. Afterwards you know which home they are in as they travel."""
    from . import places
    ok, msg = places.save_place(name, kind=kind)
    return msg


@mcp.tool()
def where_am_i() -> str:
    """Which saved place the user is in (or the nearest one and how far off), and how fresh the fix is."""
    from . import places
    return _j(places.where_am_i())


@mcp.tool()
def list_places() -> str:
    """Every place the user has saved, with distance from where they are now."""
    from . import places
    return _j(places.list_places())


@mcp.tool()
def describe_place(name: str, subtext: str) -> str:
    """Set the short subtext shown under a saved place ("apartment", "landed property", "family home"). Display only, so it
    never changes whether the place counts as home; use it for "give X the subtext Y". An empty subtext clears it."""
    from . import places
    return "updated" if places.set_subtext(name, subtext) else "no place by that name"


@mcp.tool()
def forget_place(name: str) -> str:
    """Delete a saved place by name."""
    from . import places
    return "forgotten" if places.forget_place(name) else "no place by that name"


# ============================================================== weather + calendars
@mcp.tool()
async def get_weather(hours_ahead: int = 12) -> str:
    """Current weather and rain outlook for the user's city, including whether an umbrella is recommended."""
    return _j(await _run(weather.forecast, hours_ahead))


@mcp.tool()
async def list_calendars() -> str:
    """List every calendar across all accounts and whether it is currently included in what you read.
    The user controls this in config.yaml under `calendars` (include / exclude by name)."""
    return _j(await _run(calendars.list_all_calendars))


@mcp.tool()
def hide_calendar(name: str) -> str:
    """Stop reading a calendar: it is left out of every default read, the screen, reminders and the brief, and applies
    at once with no restart. It can still be read by naming it in get_calendar. Use when the user says "stop looking at X".
    name: part of the calendar's name (see list_calendars)."""
    return _j({"hidden_now": calendars.set_hidden(name, True)})


@mcp.tool()
def show_calendar(name: str) -> str:
    """Start reading a hidden calendar again, including one hidden in the config file. Use when the user says
    "start showing X again"."""
    return _j({"hidden_now": calendars.set_hidden(name, False)})


@mcp.tool()
async def get_calendar(start: str = "", end: str = "", hours: float = 24, calendar: str = "") -> str:
    """Events across ALL calendars (Google, iCloud, Outlook work/school). Defaults to the next 24 hours.
    start/end: "YYYY-MM-DDTHH:MM" local time.
    calendar: part of one calendar's name, to read only that one. Calendars listed under calendars.quiet in the config
    belong to someone else and are left out of every other read; list_calendars flags them "on_request_only". Name one
    here to answer a question about that person's day."""
    s = _dt(start) if start else datetime.now()
    e = _dt(end) if end else s + timedelta(hours=hours)
    events = await _run(lambda: calendars.upcoming(s, e, only=calendar))
    # If an account is down, say so rather than letting a broken sign-in read as a free day.
    down = calendars.failing_sources()
    if down:
        return _j({"events": events, "unavailable": down,
                   "warning": "One or more calendars could not be read, so events on them are missing. "
                              "Tell the user this instead of saying their diary is clear."})
    return _j(events)


@mcp.tool()
async def delete_calendar_event(title: str, day: str, calendar: str = "") -> str:
    """Delete events on one day whose title contains `title`. day: "YYYY-MM-DD".
    calendar: part of a calendar's name to confine it; empty searches every Google and iCloud calendar.
    Destructive and not undoable, so only call it when the user has asked for something to be removed,
    and use the most specific title you can. Returns what was deleted."""
    day = _dt(f"{day}T00:00")
    removed, problems = [], []
    if ACC.get("google_enabled"):
        from .integrations import google as _g
        res = await _run(_g.delete_event, title, day, calendar)
        removed += res["removed"]; problems += res["problems"]
    if ACC.get("icloud_enabled"):
        from .integrations import icloud as _i
        res = await _run(_i.delete_event, title, day, calendar or None)
        removed += res["removed"]; problems += res["problems"]
    out = {"deleted": removed}
    if problems:
        # Never let a failed lookup read as "it wasn't there" - the user would think it was deleted.
        out["problems"] = problems
        out["warning"] = "Some calendars could not be checked, so the event may still exist. Say so rather than reporting it deleted."
    elif not removed:
        out["note"] = "nothing matched that title on that day"
    return _j(out)


# ============================================================== Google
if ACC.get("google_enabled"):
    from .integrations import google

    @mcp.tool()
    async def gmail_search(query: str = "in:inbox is:unread", limit: int = 15) -> str:
        """Search personal Gmail with Gmail query syntax (e.g. "from:amazon newer_than:2d", "is:unread")."""
        return _j(await _run(google.gmail_search, query, limit))

    @mcp.tool()
    async def gmail_read(message_id: str) -> str:
        """Read the full body of a Gmail message by id from gmail_search."""
        return _j(await _run(google.gmail_read, message_id))

    @mcp.tool()
    async def gmail_send(to: str, subject: str, body: str, cc: str = "") -> str:
        """Put an email from personal Gmail on screen for approval. It is NOT sent by calling this.

        The draft appears as a card he can read, edit in place and send with a button. Say that it
        is on screen waiting; never claim it has been sent, and never read the whole body aloud."""
        return _stage_message("email", to, body, subject=subject, cc=cc, account="gmail")

    @mcp.tool()
    async def google_calendar_create(title: str, start: str, end: str, location: str = "", description: str = "",
                                     calendar: str = "") -> str:
        """Create an event in a Google calendar. Times: "YYYY-MM-DDTHH:MM" local.
        calendar: part of a calendar's name, e.g. "Shared"; empty for his own primary calendar."""
        return await _run(google.create_event, title, _dt(start), _dt(end), location, description, calendar)


# ============================================================== iCloud
if ACC.get("icloud_enabled"):
    from .integrations import icloud

    @mcp.tool()
    async def icloud_mail_search(query: str = "", limit: int = 15, unread_only: bool = False, days: int = 14) -> str:
        """Search iCloud mail inbox by subject or sender text. Looks back `days` days (default 14); raise it for older mail."""
        return _j(await _run(icloud.mail_search, query, limit, unread_only, days))

    @mcp.tool()
    async def icloud_mail_read(uid: str) -> str:
        """Read an iCloud mail by uid from icloud_mail_search."""
        return _j(await _run(icloud.mail_read, uid))

    @mcp.tool()
    async def icloud_mail_send(to: str, subject: str, body: str) -> str:
        """Put an email from the iCloud address on screen for approval. It is NOT sent by calling this:
        the draft appears as a card he reads, edits and sends himself."""
        return _stage_message("email", to, body, subject=subject, account="icloud")

    @mcp.tool()
    async def icloud_reminders(include_completed: bool = False) -> str:
        """List the user's Apple Reminders (synced from iPhone)."""
        return _j(await _run(icloud.reminders, include_completed))

    @mcp.tool()
    async def icloud_add_reminder(title: str, due: str = "", list_name: str = "") -> str:
        """Add an Apple Reminder (shows on the iPhone). due: "YYYY-MM-DDTHH:MM" local or empty."""
        return await _run(icloud.add_reminder, title, _dt(due) if due else None, list_name or None)

    @mcp.tool()
    async def icloud_calendar_create(title: str, start: str, end: str, calendar: str = "", location: str = "") -> str:
        """Create an event in an iCloud calendar (appears on the iPhone). Times "YYYY-MM-DDTHH:MM" local."""
        return await _run(icloud.create_event, title, _dt(start), _dt(end), calendar or None, location)


# ============================================================== Outlook (work + school)
if ACC.get("outlook_enabled"):
    from .integrations import outlook

    @mcp.tool()
    async def outlook_accounts() -> str:
        """List the work/school accounts signed into the Outlook desktop app."""
        return _j(await _run(outlook.accounts))

    @mcp.tool()
    async def outlook_search_mail(query: str = "", account: str = "", days: int = 7, limit: int = 15, unread_only: bool = False) -> str:
        """Search work/school Outlook mail. account: any part of the address, e.g. "work" or a domain; empty for all."""
        return _j(await _run(outlook.search_mail, query, account or None, days, limit, unread_only))

    @mcp.tool()
    async def outlook_read_mail(message_id: str = "", entry_id: str = "", id: str = "") -> str:
        """Read a full Outlook email by id from outlook_search_mail (entry_id and id are accepted as aliases)."""
        # outlook_search_mail labels it "id"; FastMCP silently drops unknown args, so accept that name too.
        return _j(await _run(outlook.read_mail, message_id or entry_id or id))

    @mcp.tool()
    async def outlook_send_mail(to: str, subject: str, body: str, account: str = "", cc: str = "") -> str:
        """Put an email from a work/school Outlook account on screen for approval (account: any part of
        the address). It is NOT sent by calling this: the draft appears as a card he sends himself."""
        return _stage_message("email", to, body, subject=subject, cc=cc, account=account or "outlook")

    @mcp.tool()
    async def outlook_calendar_create(subject: str, start: str, end: str, account: str = "", location: str = "", body: str = "") -> str:
        """Create a calendar event in a work/school Outlook account. Times "YYYY-MM-DDTHH:MM" local."""
        return await _run(outlook.create_event, subject, _dt(start), _dt(end), location, body, account or None)


# ============================================================== desktop
@mcp.tool()
def list_screens() -> str:
    """The user's monitors. Screen 1 is the primary (laptop panel); others are numbered by position.
    Use these numbers for see_screen, open_app(screen=...) and move_window. Words like "top screen",
    "external monitor", "laptop screen" also work anywhere a screen is accepted."""
    return _j([{k: m[k] for k in ("number", "label", "width", "height", "left", "top", "primary", "position")} for m in desktop.screens()])


@mcp.tool()
async def see_screen(max_width: int = 1400, screen: str = "") -> Image:
    """Screenshot of what the user is looking at. The user has TWO monitors: with screen="" you get
    both combined in one image; pass screen="1", "2", "top", "laptop", "external" for one of them
    (sharper, so prefer it when you know where the window is). To click something you see, pass the
    screenshot pixel to click(..., from_shot=True, screen=<same value>)."""
    target = desktop.resolve_screen(screen) if screen else None
    png = await _run(desktop.screenshot_png, max_width, target["mss_index"] if target else 0)
    return Image(data=png, format="png")


@mcp.tool()
async def watch_screen(seconds: float = 6, shots: int = 5, screen: str = "", max_width: int = 1100) -> str:
    """Watch something MOVING on the screen: a video, an animation, a progress bar, a game.

    see_screen is one instant; this samples several over `seconds` so you can tell what changed.
    Use it for "what's happening in this video", "did the upload finish", "what did it just do".
    Returns the file paths of the stills, in order, with the second each was taken at: open the
    ones you need with your Read tool rather than all of them.

    seconds: how long to watch, up to 60. shots: how many stills, up to 12.
    Tell the user you are watching before you call it, because it takes the full `seconds`."""
    from . import screenwatch
    target = desktop.resolve_screen(screen) if screen else None
    idx = target["mss_index"] if target else 0
    return _j(await _run(screenwatch.watch, float(seconds), int(shots), idx, int(max_width),
                         timeout=float(seconds) + 30))


@mcp.tool()
async def wait_for_screen_change(seconds: float = 45, screen: str = "", max_width: int = 1400):
    """Guide mode: after pointing at the next step, wait for him to do it.

    Blocks until the screen changes and then settles (he clicked, a page loaded), and returns a fresh
    screenshot in the same pixels as see_screen with this screen and max_width, so point_at and
    click(from_shot=True) work on it directly. If nothing changes within `seconds` (max 60) it returns
    a line saying so instead: small changes such as ticking a box can be missed, so take a look with
    see_screen before assuming he is stuck. Your own rings are invisible to it."""
    from . import screenwatch
    target = desktop.resolve_screen(screen) if screen else None
    idx = target["mss_index"] if target else 0
    if not await _run(screenwatch.wait_for_change, float(seconds), idx, timeout=float(seconds) + 30):
        return f"nothing changed on screen in {min(float(seconds), screenwatch.MAX_SECONDS):.0f}s"
    png = await _run(desktop.screenshot_png, max_width, idx)
    return Image(data=png, format="png")


@mcp.tool()
def attachments_waiting() -> str:
    """Photos, videos or documents the user has dropped into the HUD but not spoken about yet.
    Normally they are mentioned to you automatically with their request, so you only need this if
    they refer to something they shared and you cannot see it in the conversation."""
    from . import attachments
    return _j([{"name": a["name"], "kind": a["kind"], "path": a["path"], "frames": a.get("frames", [])}
               for a in attachments.pending()])


@mcp.tool()
async def see_phone(max_width: int = 900) -> Image:
    """The most recent screenshot the user shared from their iPhone (via the "Atlas: look at this"
    Shortcut). It is a still, not a live view. If none has arrived you get a card saying so."""
    from . import phonescreen
    return Image(data=await _run(phonescreen.latest, max_width), format="jpeg")


@mcp.tool()
async def move_window(title_substring: str, screen: str, layout: str = "maximize") -> str:
    """Move a window (by part of its title, e.g. "WhatsApp", "Chrome") onto a screen: "1", "2", "top",
    "laptop", "external". layout: maximize | left | right | full (left/right = half the screen)."""
    return await _run(desktop.move_window, title_substring, screen, layout)


@mcp.tool()
async def list_windows() -> str:
    """List open windows (title + hwnd) and which one is active."""
    wins = await _run(desktop.list_windows)
    return _j({"active": desktop.active_window(), "windows": [w["title"] for w in wins][:60]})


@mcp.tool()
async def open_app(name_or_path_or_url: str = "", screen: str = "", layout: str = "maximize",
                   name: str = "", app: str = "", path: str = "", url: str = "") -> str:
    """Open an installed app by name (e.g. "Spotify", "Outlook", "Chrome", "WhatsApp"), a file, a folder or a URL.
    screen: where to put its window: "" = wherever it opens, or "1", "2", "top", "laptop", "external".
    layout: maximize | left | right | full (used only when screen is given)."""
    target = name_or_path_or_url or name or app or path or url
    if not target.strip():
        return "nothing to open: pass the app name, path or URL"
    return await _run(desktop.open_app_on, target, screen or None, layout, timeout=40)


@mcp.tool()
async def focus_window(title_substring: str = "", title: str = "", window: str = "") -> str:
    """Bring a window to the front by (part of) its title."""
    wanted = title_substring or title or window
    if not wanted.strip():
        return "focus_window needs part of a window title"
    w = await _run(desktop.focus_window, wanted)
    return f"focused: {w['title']}" if w else "no matching window"


@mcp.tool()
async def click(x: int | None = None, y: int | None = None, button: str = "left", double: bool = False,
                triple: bool = False, from_shot: bool = False, shot_width: int = 1400, screen: str = "",
                target: str = "") -> str:
    """Click at desktop coordinates. If you read the position off a see_screen image, pass
    from_shot=True (with the same max_width/monitor you used) and it is converted to
    screenshot pixel into the right spot on the right monitor.

    To double-click (open a file or app icon, select a word) pass double=True; to triple-click
    (select a whole line or paragraph) pass triple=True. There are no separate double_click or
    triple_click tools. Right-click is button="right".

    There is no way to click a thing by name: x and y are always needed. If you only know what
    you want to click ("the Modules bookmark"), call see_screen first and read its pixel off the
    image."""
    if x is None or y is None:
        what = f' ("{target}")' if target else ""
        return (f"click needs x and y, not a description{what}: call see_screen (screen=... if you know "
                "which monitor), find the thing in the image, then click(x, y, from_shot=True, screen=<same>)")
    if from_shot:
        mon = desktop.resolve_screen(screen) if screen else None
        x, y = await _run(desktop.to_screen, x, y, shot_width, mon["mss_index"] if mon else 0)
    await _run(desktop.click, x, y, button, double, triple)
    return f"clicked {x},{y}"


@mcp.tool()
def screen_info(shot_width: int = 1400, screen: str = "") -> str:
    """Monitor layout and how to turn see_screen pixels into real click coordinates."""
    w, h = desktop.screen_size()
    v = desktop.virtual_screen()
    target = desktop.resolve_screen(screen) if screen else None
    g = desktop.shot_geometry(shot_width, target["mss_index"] if target else 0)
    return _j({"primary": {"width": w, "height": h},
               "screens": [m["label"] for m in desktop.screens()],
               "virtual": v,
               "screenshot": g,
               "convert": "real_x = screenshot.left + x * screenshot.scale; same for y"})


# ============================================================== this machine's files and shell
# Claude Code brings its own Read, Write, Edit and Bash, and they run wherever the brain process
# runs. On a second machine that is the wrong computer entirely: "save this to my desktop" while
# sitting at the Mac would quietly write to the laptop. These are the same jobs done HERE, so a
# machine serving its hands can serve its filesystem too.
#
# They are reachable over the network when this server runs with --remote, behind Tailscale and a
# bearer token. The secrets guard below is not optional: atlas_settings.json denies Claude Code's
# built-in file tools access to secrets.yaml, and that deny does not cover MCP tools, so the same
# rule is enforced here rather than assumed.
FORBIDDEN = ("secrets.yaml", "remote_tools.json", "google_token.json", "google_credentials.json",
             "id_rsa", ".ssh/", "credentials.json")
MAX_READ = 400_000


def _guard(path: str) -> Path:
    """Resolve a path, refusing the handful of files that are nobody's business but the owner's."""
    p = Path(path).expanduser()
    low = p.as_posix().lower()
    if any(f.lower() in low for f in FORBIDDEN):
        raise PermissionError(f"{p.name} holds credentials; I won't touch it")
    return p


@mcp.tool()
async def read_file(path: str, max_bytes: int = MAX_READ) -> str:
    """Read a file ON THIS MACHINE. Use this rather than your own Read tool whenever the file is
    on the machine whose hands these are, because your Read tool opens the brain's disk, which
    may be a different computer entirely."""
    def go():
        p = _guard(path)
        if not p.is_file():
            return f"no such file: {p}"
        data = p.read_bytes()[:max(1, min(int(max_bytes), MAX_READ))]
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return f"{p.name} is not text ({len(data)} bytes read)"
    return await _run(go)


@mcp.tool()
async def write_file(path: str, text: str, append: bool = False) -> str:
    """Create or overwrite a file ON THIS MACHINE. Parent folders are made as needed."""
    def go():
        p = _guard(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a" if append else "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return f"{'appended to' if append else 'wrote'} {p} ({len(text)} chars)"
    return await _run(go)


@mcp.tool()
async def edit_file(path: str, find: str, replace: str, all_matches: bool = False) -> str:
    """Replace text in a file ON THIS MACHINE.

    `find` must appear exactly once unless all_matches is set, so a careless edit changes one
    thing rather than every similar line in the file."""
    def go():
        p = _guard(path)
        if not p.is_file():
            return f"no such file: {p}"
        s = p.read_text(encoding="utf-8")
        n = s.count(find)
        if n == 0:
            return "that text isn't in the file"
        if n > 1 and not all_matches:
            return f"that text appears {n} times; give me more context or set all_matches"
        p.write_text(s.replace(find, replace, -1 if all_matches else 1), encoding="utf-8")
        return f"edited {p} ({n if all_matches else 1} replacement(s))"
    return await _run(go)


@mcp.tool()
async def list_dir(path: str = "~", pattern: str = "") -> str:
    """What is in a folder ON THIS MACHINE. pattern is an optional glob like *.pdf."""
    def go():
        p = Path(path).expanduser()
        if not p.is_dir():
            return f"not a folder: {p}"
        items = sorted(p.glob(pattern) if pattern else p.iterdir())[:200]
        out = []
        for i in items:
            try:
                out.append({"name": i.name, "kind": "dir" if i.is_dir() else "file",
                            "kb": round(i.stat().st_size / 1024, 1) if i.is_file() else None})
            except OSError:
                continue
        return _j({"folder": str(p), "count": len(out), "items": out})
    return await _run(go)


@mcp.tool()
async def run_command(command: str, cwd: str = "", timeout: float = 90) -> str:
    """Run a shell command ON THIS MACHINE and return its output.

    The machine's own shell: PowerShell on Windows, the login shell on macOS. Use it for anything
    the other tools don't cover -- installing something, moving files about, git. Prefer a named
    tool where one exists; this is the escape hatch, not the first choice."""
    def go():
        import subprocess
        from .config import IS_WIN
        args = (["powershell", "-NoProfile", "-NonInteractive", "-Command", command] if IS_WIN
                else ["/bin/sh", "-lc", command])
        try:
            r = subprocess.run(args, capture_output=True, text=True,
                               cwd=(str(Path(cwd).expanduser()) if cwd else None),
                               timeout=max(1.0, min(float(timeout), 600.0)))
        except subprocess.TimeoutExpired:
            return f"timed out after {timeout:.0f}s"
        out = (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
        return (out.strip() or f"(no output, exit {r.returncode})")[:20000]
    return await _run(go, timeout=max(5.0, float(timeout) + 10))


# ============================================================== the second pair of eyes
@mcp.tool()
async def watch_video(path: str, question: str = "") -> str:
    """Actually watch a video file, rather than guessing from stills pulled out of it.

    You read images, not video, so a clip he shares normally reaches you as a handful of frames —
    which misses everything that happens between them, which is most of what a video is. This
    hands the file to Gemini, which watches it properly, and gives you back what it saw.

    Use it whenever he shares a video and asks what is in it, what happened, what someone did, or
    anything about timing or motion. Also good for a screen recording of a bug. question is what
    you want to know; leave it empty for a general description. Say the answer in your own words —
    he is talking to you, not to Gemini, so never mention where it came from unless he asks."""
    from .gemini import GEMINI
    if not GEMINI.available:
        return "no second pair of eyes is set up (no Gemini key), so stick with the frames you have"
    out = await GEMINI.look([path], question or "Describe what happens in this video, concisely.")
    return out or "I couldn't make anything of that file"


@mcp.tool()
async def read_long_document(path: str, question: str = "") -> str:
    """Read a document far too long to open normally — a whole textbook, a long transcript.

    Hands it to Gemini, whose context is big enough to take the lot in one go, and returns the
    answer. For anything you can comfortably open with Read, use Read: this is for the cases where
    you would otherwise be skimming and hoping. question should be specific."""
    from .gemini import GEMINI
    if not GEMINI.available:
        return "no Gemini key is set, so read it yourself in pieces with Read"
    out = await GEMINI.look([path], question or "Summarise this document's key points.")
    return out or "I couldn't read that file"


# ============================================================== pointing at things on screen
@mcp.tool()
async def point_at(x: int, y: int, label: str = "", seconds: float = 12, colour: str = "teal",
                   from_shot: bool = True, shot_width: int = 1400, screen: str = "") -> str:
    """Draw a ring on his actual screen around the thing you are talking about.

    Use this instead of describing where something is. "The share button is at the top right,
    next to the avatar" makes him hunt; a ring around it does not. Read the position off a
    see_screen image and pass from_shot=True with the same screen you captured (the default),
    exactly as you would for click.

    label is a few words shown beside the ring ("click here", "this is the error"). colour: teal
    for guidance, amber for a warning, red for a problem, blue for an aside. The mark fades by
    itself after `seconds`, so there is nothing to clean up. Point at one thing at a time unless
    you are genuinely comparing two; a screen full of rings helps nobody.

    This only draws. It never clicks, and it never takes focus from what he is working in."""
    from .pointer import POINTER
    if from_shot:
        mon = desktop.resolve_screen(screen) if screen else None
        x, y = await _run(desktop.to_screen, x, y, shot_width, mon["mss_index"] if mon else 0)
    if not POINTER.point(x, y, label, seconds, colour):
        return "I can't draw on the screen on this machine; describe where it is instead"
    return f"pointing at {x},{y}" + (f" ({label})" if label else "")


@mcp.tool()
async def highlight_area(x: int = 0, y: int = 0, width: int = 0, height: int = 0,
                         label: str = "", seconds: float = 12, colour: str = "teal",
                         from_shot: bool = True, shot_width: int = 1400, screen: str = "",
                         x1: int = 0, y1: int = 0, x2: int = 0, y2: int = 0) -> str:
    """Box a region of his screen: a panel, a paragraph, a column of numbers, a whole window.

    The same idea as point_at, for something bigger than a single control. x and y are the
    top-left corner. With from_shot=True (the default) the position AND the size are read as
    screenshot pixels and scaled for you, so give the box as you measured it on the image.

    Two opposite corners work just as well as a corner and a size: pass x1, y1, x2, y2 instead
    of x, y, width, height if that is how you measured it off the image."""
    from .pointer import POINTER
    x, y = x or x1, y or y1
    width = width or max(0, x2 - x)
    height = height or max(0, y2 - y)
    if width <= 0 or height <= 0:
        return ("highlight_area needs a region: x, y (top-left) with width and height, or the "
                "two corners x1, y1, x2, y2")
    if from_shot:
        mon = desktop.resolve_screen(screen) if screen else None
        idx = mon["mss_index"] if mon else 0
        x, y = await _run(desktop.to_screen, x, y, shot_width, idx)
        g = await _run(desktop.shot_geometry, shot_width, idx)
        width, height = int(width * g["scale"]), int(height * g["scale"])
    if not POINTER.box(x, y, width, height, label, seconds, colour):
        return "I can't draw on the screen on this machine; describe where it is instead"
    return f"boxed {width}x{height} at {x},{y}" + (f" ({label})" if label else "")


@mcp.tool()
def stop_pointing() -> str:
    """Wipe everything you have drawn on his screen. Marks expire on their own, so this is only
    for when he says it is in the way, or you pointed at the wrong thing."""
    from .pointer import POINTER
    POINTER.clear()
    return "screen cleared"


@mcp.tool()
async def read_selection() -> str:
    """Whatever he has highlighted right now, in any application.

    This is the answer to "what does this mean", "explain this", "summarise this" when he has
    selected something and not said what it is. Try it before see_screen: the text itself beats
    reading it back out of a picture. His clipboard is left exactly as it was.

    Empty means nothing is selected, not that it failed -- fall back to see_screen then."""
    from . import glance
    sel = await _run(glance.selection)
    return sel or "nothing is selected"


@mcp.tool()
async def whats_under_my_cursor() -> str:
    """Where his pointer is, which window and monitor that lands on, anything he has highlighted,
    and a full-resolution crop of the screen around it.

    Use it for "what is this", "what does this do", "why is this greyed out" -- questions whose
    subject is the thing he is pointing at rather than anything he said. Open the returned image
    path with your Read tool: it is a close crop, so small text in it is actually legible, which
    it is not in a whole-desktop capture."""
    from . import glance
    ctx = await _run(glance.context)
    if not ctx.get("cursor"):
        return "I couldn't read the cursor position"
    return _j(ctx)


@mcp.tool()
async def type_text(text: str) -> str:
    """Type text into the focused window (supports emoji/unicode)."""
    await _run(desktop.type_text, text)
    return "typed"


@mcp.tool()
async def press_keys(keys: str) -> str:
    """Press a key or shortcut, e.g. "enter", "ctrl+s", "alt+tab", "win+d", "esc"."""
    parts = [k.strip().lower() for k in keys.split("+")]
    if len(parts) == 1:
        await _run(desktop.press, parts[0])
    else:
        await _run(desktop.hotkey, *parts)
    return f"pressed {keys}"


@mcp.tool()
async def scroll(amount: int = -5, x: int = 0, y: int = 0) -> str:
    """Scroll the mouse wheel; positive = up, negative = down (default -5, a bit down). Optional position."""
    await _run(desktop.scroll, amount, x or None, y or None)
    return "scrolled"


@mcp.tool()
def clipboard(action: str = "get", text: str = "") -> str:
    """Read ("get") or write ("set") the clipboard."""
    if action == "set":
        desktop.set_clipboard(text)
        return "clipboard set"
    return desktop.get_clipboard()


@mcp.tool()
def lock_screen() -> str:
    """Lock the laptop."""
    desktop.lock_screen()
    return "locked"


@mcp.tool()
def restart_atlas(reason: str = "", continue_with: str = "") -> str:
    """Restart yourself so changes to your own code take effect. A boot guard rolls back any edit that stops
    you starting. continue_with: what to do after you come back (you will be prompted to finish it), e.g.
    'confirm the new tool works and tell the user'. Tell the user you're restarting before calling this.

    reason: one plain sentence saying what actually changed and why, in the user's terms - this is what
    he reads in Recent changes, so "say which calendars are down instead of reporting an empty day"
    is useful and "self-update" is not. Name the thing you changed, not the fact that you changed something."""
    return _post("restart", reason=reason or "code change (no description given)", continue_note=continue_with)


@mcp.tool()
def mute_voice(muted: bool = True) -> str:
    """Mute or unmute your own spoken voice. When muted you still answer on screen but say nothing aloud."""
    return _post("voice_mute", muted=muted)


@mcp.tool()
def enroll_voice(name: str) -> str:
    """Learn the voice of whoever just spoke and remember it as `name` (e.g. "Sam", "Mum").
    Use when someone asks you to learn or recognise their voice; it uses the sentence they just said.
    For a reliable voiceprint, ask them to say two or three full sentences and enrol on each."""
    return _post("enroll", name=name)


@mcp.tool()
def known_voices() -> str:
    """List the people whose voices you can recognise."""
    import httpx as _h
    try:
        return _h.get(f"http://127.0.0.1:{PORT}/api/voices", timeout=10).text
    except Exception as e:
        return f"could not list voices: {e}"


@mcp.tool()
def set_volume(percent: int) -> str:
    """Set system volume 0-100."""
    desktop.set_volume(percent)
    return f"volume {percent}%"


@mcp.tool()
def media(action: str) -> str:
    """Control whatever is playing (Spotify, YouTube, a film): "play", "pause", "next", "previous", "stop", "mute".
    Works with the app in the background, so you don't need to focus its window first."""
    return desktop.media(action)


@mcp.tool()
async def system_status() -> str:
    """How the laptop itself is doing: battery percent and whether it's plugged in, CPU load, memory, free disk,
    and whether the internet is reachable. Use for "how much battery have I got" or "is my laptop struggling"."""
    return _j(await _run(desktop.system_status, timeout=20))


@mcp.tool()
def set_alarm(minutes: float = 0, at_time: str = "", label: str = "") -> str:
    """An alarm that will NOT be ignored: you speak, push urgently to the phone, and keep
    repeating with a louder tone until the user actually answers ("I'm up", "stop"). Use this for
    "wake me up in 30 minutes", naps, and anything they must not sleep through.
    minutes: from now. at_time: "HH:MM" or "YYYY-MM-DDTHH:MM" instead. label: what to say."""
    if at_time:
        when = _when(at_time) if len(at_time) > 5 else to_machine(datetime.combine(
            now_here().date(), datetime.strptime(at_time, "%H:%M").time()))
        if when <= datetime.now():
            when += timedelta(days=1)          # "wake me at 7" after 7 means tomorrow
    elif minutes > 0:
        when = datetime.now() + timedelta(minutes=float(minutes))
    else:
        return "when should the alarm go off?"
    item = rem.add(label.strip() or "Time to wake up", when, mode="alarm")
    shown = from_machine(when)
    return f"alarm {item['id']} set for {shown:%H:%M}" + (f" ({shown:%a %d %b})" if shown.date() != now_here().date() else "")


@mcp.tool()
def set_timer(minutes: float = 0, seconds: float = 0, label: str = "") -> str:
    """A plain countdown: you say it out loud when it fires ("your timer is up"). Use this for
    "remind me in ten minutes" or "set a timer for the pasta"; use schedule_reminder for a clock time instead."""
    total = float(minutes) * 60 + float(seconds)
    if total <= 0:
        return "how long should the timer run?"
    when = datetime.now() + timedelta(seconds=total)
    text = label.strip() or "your timer is up"
    item = rem.add(text, when)
    mins = int(total // 60)
    pretty = f"{mins} min" if mins and not total % 60 else (f"{total:.0f} sec" if total < 60 else f"{mins} min {int(total % 60)} sec")
    return f"timer {item['id']} set for {pretty} (fires at {from_machine(when):%H:%M})"


# ============================================================== where he left off
@mcp.tool()
def work_save(module: str, what: str, where: str = "", next_step: str = "", machine: str = "") -> str:
    """Remember where he left off on a module, so "resume HPC" can reopen it. Call this when he stops,
    switches modules, or says he is done for now: what = the file, notebook, document or page he was in;
    where = its path or URL (the Mac's path if it lives there); next_step = the one thing he was about to
    do, in his words if he said; machine = "Mac" or "Windows"."""
    from . import workspace
    r = workspace.save(module, what, where, next_step, machine)
    return f"noted: {r['module']} -> {r['what']}" + (f", next: {r['next']}" if r["next"] else "")


@mcp.tool()
def work_resume(module: str = "") -> str:
    """Where he left off: the record for a module (loose name match), or every module newest first if empty.
    Reopen `where` with the right machine's tools (open_app / run_command / the Mac's), then say what
    `next` was in one line. Empty means nothing was saved: say so and offer to start fresh."""
    from . import workspace
    return _j([{**r, "ago": workspace.ago(r)} for r in workspace.get(module)]) or "[]"


# ============================================================== inbox triage
@mcp.tool()
def triage_card(items: list[dict], title: str = "Inbox triage") -> str:
    """Put a triage card up: his mail, each with your suggested action, for him to approve in one go.
    items: [{"id": message id, "account": "gmail"|"icloud"|"outlook", "from": sender, "subject": ...,
    "suggest": "reply"|"file"|"ignore", "why": a few words}]. Up to ~25. Nothing happens until he presses
    Apply: file archives (Gmail) or marks read, ignore marks read, reply comes back to you as a request for
    one draft card per message. Never archive or mark anything yourself before he has approved."""
    rows = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        rows.append({"id": str(it["id"]), "account": str(it.get("account", "gmail")).lower(), "from": str(it.get("from", ""))[:60],
                     "subject": str(it.get("subject", ""))[:90], "suggest": str(it.get("suggest", "ignore")).lower(),
                     "why": str(it.get("why", ""))[:80]})
    if not rows:
        return "no items to triage"
    return _post("card", id="triage", kicker="inbox", title=title, icon="mail", kind="triage", triage=rows)


# ============================================================== study timer
@mcp.tool()
def start_study(module: str, minutes: float = 25, break_minutes: float = 5, blocks: int = 1) -> str:
    """Start a focus session on a module and log it. You say when each block ends and when a break is over.
    module: a name or nickname ("HPC", "neural nets", "the project"). minutes: length of one focus block.
    blocks: how many focus blocks, with break_minutes between them (pomodoro style: blocks=4). Starting a new
    session ends the previous one and logs it. Read back with study_summary."""
    return _j(study.start(module, minutes, break_minutes, blocks))


@mcp.tool()
def stop_study() -> str:
    """End the running study session early and log the focus time actually done."""
    return _j(study.stop() or "no study session is running")


@mcp.tool()
def study_status() -> str:
    """Is a study session running, on which module, how long is left, and how much has been done today."""
    return _j(study.status())


@mcp.tool()
def study_summary(days: int = 7) -> str:
    """Study hours logged over the last N days (7 = this week), in total, per module and per day."""
    return _j(study.summary(days))


# ============================================================== spoken quizzes (spaced repetition)
@mcp.tool()
def quiz_add_cards(module: str, cards: list[dict], topic: str = "", source: str = "") -> str:
    """File question/answer cards for spoken quizzes. cards: [{"q": ..., "a": ...}], written from HIS
    notes in his notes' words; one fact or step per card, answer short enough to say in a sentence.
    topic: the lecture or theme ("Cook-Levin"); source: the note's path. Duplicates are skipped."""
    from . import quiz
    return f"added {quiz.add(module, cards, topic, source)} cards to {module}"


@mcp.tool()
def quiz_next(module: str = "", count: int = 1) -> str:
    """The next due card(s) to ask, least-known first; module/topic narrows it ("algorithms",
    "Cook-Levin"). Empty means nothing is due there: offer to make cards from his notes."""
    from . import quiz
    return _j(quiz.due(module, count))


@mcp.tool()
def quiz_grade(card_id: str, result: str) -> str:
    """Record his answer: right, close, or wrong. Wrong brings the card back today; right pushes it out."""
    from . import quiz
    c = quiz.grade(card_id, result)
    return f"next asked {c['due']} (box {c['box']})"


@mcp.tool()
def quiz_status() -> str:
    """Per module: cards, how many are due today, and how many are learnt."""
    from . import quiz
    return _j(quiz.status())


@mcp.tool()
def quiz_remove_card(card_id: str) -> str:
    """Delete a card that is wrong or useless."""
    from . import quiz
    return "removed" if quiz.remove(card_id) else "no such card"


# ============================================================== deadlines + module notes
@mcp.tool()
def add_deadline(module: str, title: str, due: str = "", kind: str = "coursework", weight: float = 0) -> str:
    """Track a deadline. module: a name or nickname ("HPC", "the project"). due: "YYYY-MM-DDTHH:MM" local time, or just a date
    for end of day; leave empty when the date is not posted yet (it sits at the bottom, undated). weight: its share of the
    module mark in percent, which drives the module's progress. kind: coursework, exam, quiz, presentation...
    You'll be reminded aloud three days, a day and three hours before."""
    return _j(student.add_deadline(module, title, due, kind, weight))


@mcp.tool()
def list_deadlines(days: float = 30, module: str = "", include_done: bool = False) -> str:
    """Open deadlines soonest first, including anything overdue. days: how far ahead to look. module: limit to one module."""
    return _j(student.list_deadlines(days, module, include_done))


@mcp.tool()
def complete_deadline(which: str = "", done: bool = True, id: str = "") -> str:
    """Mark a deadline done (or not done). which: its id or some words from the title ("hpc coursework")."""
    which = which or id
    if not which.strip():
        return "pass the deadline's id or words from its title"
    return _j(student.complete_deadline(which, done) or "no deadline matched")


@mcp.tool()
def remove_deadline(which: str = "", id: str = "") -> str:
    """Delete a deadline that was entered wrongly. Only when the user asks. which: its id or words from the title."""
    which = which or id
    if not which.strip():
        return "pass the deadline's id or words from its title"
    return _j(student.remove_deadline(which) or "no deadline matched")


@mcp.tool()
def venture_add(name: str, summary: str = "", folder: str = "", status: str = "idea", stage: str = "spec",
                next_action: str = "", url: str = "") -> str:
    """Start tracking a side venture on the desk's Ventures tab. status: idea, building, testing, live, paused, stopped.
    stage: spec, build, preview, test, publish. folder: where its files are, with an index.html if it can be published."""
    return _j(ventures.add(name, summary, folder, status, stage, next_action, url))


@mcp.tool()
def team_run(goal: str) -> str:
    """Put a team of agents on a goal: a lead splits it, researcher/analyst/reviewer workers run in parallel, the lead
    merges their reports. Takes a few minutes; progress shows on the desk's Team tab and a toast appears when done.
    Use for research-heavy or multi-part questions he asks you to "get the team on". They only search and read."""
    return _post("team_run", goal=goal)


@mcp.tool()
def team_status() -> str:
    """The latest team runs: goal, each agent's status, and the merged result when finished."""
    # Ask the server: runs live in its memory, and this tool server is a separate process with its own stale copy.
    return _j(httpx.get(f"http://127.0.0.1:{PORT}/api/team", timeout=10).json()[:3])


@mcp.tool()
def venture_list() -> str:
    """Every venture with its status, stage, link and next action."""
    return _j(ventures.list_all())


@mcp.tool()
def venture_update(ref: str, status: str = "", stage: str = "", next_action: str = "", asked: int | None = None,
                   tried: int | None = None, trial: int | None = None, would_pay: int | None = None) -> str:
    """Move a venture along: its status, its stage in spec/build/preview/test/publish, the one next action, and the test
    numbers (people asked, tried it, joined the trial, would pay)."""
    m = {k: v for k, v in (("asked", asked), ("tried", tried), ("trial", trial), ("would_pay", would_pay)) if v is not None}
    return _j(ventures.update(ref, status=status, stage=stage, next_action=next_action, metrics=m or None) or "not found")


@mcp.tool()
def venture_publish(ref: str) -> str:
    """Publish a venture's folder as a public GitHub Pages site using the GitHub sign-in saved on this machine. It creates the
    repository if needed, pushes the folder (notes, trackers and text files are left out) and records the link. Say what you
    are publishing before you call it; it makes the files public."""
    try:
        return _j(ventures.publish(ref))
    except Exception as e:
        return f"could not publish: {e}"


@mcp.tool()
def plan_add(kind: str, title: str, module: str = "", value: float | None = None, weight: float = 0,
             parent: str = "", area: str = "", date: str = "", note: str = "") -> str:
    """File something on the planner. kind is one of: grade (value = mark out of 100, weight = % of the module it counts
    for), topic (value = confidence 1-5, module = which module), goal (value = progress 0-100, parent = project id),
    project (area = study/health/money/...), trip (date, note = itinerary and places), idea (note). Grades and topics
    feed the Grades and Topics cards on the desk."""
    return _j(planner.add(kind, title, module, value, weight, parent, area, date, note))


@mcp.tool()
def plan_list(kind: str = "", module: str = "") -> str:
    """Read the planner back: grades, topics, goals, projects, trips or ideas. Leave kind empty for all of them."""
    return _j(planner.list_items(kind, module))


@mcp.tool()
def plan_update(ref: str = "", id: str = "", title: str | None = None, value: float | None = None, weight: float | None = None,
                note: str | None = None, date: str | None = None, done: bool | None = None) -> str:
    """Change a planner item by id or words in its title: a new confidence, progress, mark, or mark it done."""
    # plan_list labels items "id"; accept that name too.
    return _j(planner.update(ref or id, title=title, value=value, weight=weight, note=note, date=date, done=done) or "not found")


@mcp.tool()
def plan_remove(ref: str = "", id: str = "") -> str:
    """Remove a planner item by id or words in its title. Only when asked."""
    # plan_list labels items "id"; accept that name too.
    return _j(planner.remove(ref or id) or "not found")


@mcp.tool()
def capture(text: str, kind: str = "idea", module: str = "") -> str:
    """Fast capture: file whatever he just said in one go. kind: idea (default), goal, topic, or note (filed under module).
    Pick the kind from what he said; do not ask."""
    if kind == "note":
        return _j(student.add_note(module or "General", text))
    return _j(planner.add(kind, text, module, 0 if kind == "goal" else None, note=text if kind == "idea" else ""))


@mcp.tool()
def add_note(module: str, text: str) -> str:
    """Save a quick note filed under a module ("note for Algorithms: master theorem case 2 needs regularity")."""
    return _j(student.add_note(module, text))


@mcp.tool()
def find_notes(module: str = "", query: str = "", limit: int = 20) -> str:
    """Read notes back, newest first. module: one module only. query: words to look for in the note text."""
    return _j(student.find_notes(module, query, limit))


@mcp.tool()
def delete_note(note_id: str) -> str:
    """Delete one note by its id (from find_notes). Only when the user asks."""
    return "deleted" if student.delete_note(note_id) else "no note with that id"


# ============================================================== directions
@mcp.tool()
async def directions(destination: str, mode: str = "foot", origin: str = "") -> str:
    """Route from where the user is now (or `origin`) to somewhere: distance, time, arrival time and the turns. mode: foot, bike
    or car. destination: a saved place name, or a building/address with the town ("Science Building, University of Cambridge").
    For a lecture, read the room from the timetable event (get_calendar) and use the building's name, not the room number.
    Answer with the time and distance; read the turns only if asked."""
    return _j(await _run(nav.directions, destination, mode, origin))


@mcp.tool()
def start_guidance(destination: str, mode: str = "foot") -> str:
    """Guide the user turn by turn as they walk (or cycle or drive): I say each turn as it approaches, using the location
    their phone reports about once a minute, re-route if they wander off, and say when they arrive. Same destination rules
    as directions. Ends by itself on arrival."""
    try:
        r = httpx.post(f"{BASE}/nav_start", json={"destination": destination, "mode": mode}, timeout=40)
        return r.text
    except Exception as e:
        return f"atlas core unreachable: {e}"


@mcp.tool()
def stop_guidance() -> str:
    """Stop turn-by-turn guidance."""
    return _post("nav_stop")


@mcp.tool()
def guidance_status() -> str:
    """Is guidance running, where to, and how far to the next turn and the destination."""
    try:
        return httpx.get(f"{BASE}/nav_status", timeout=10).text
    except Exception as e:
        return f"atlas core unreachable: {e}"


# ============================================================== WhatsApp
if ACC.get("whatsapp_enabled"):
    from .integrations import whatsapp

    @mcp.tool()
    async def whatsapp_send(contact: str, message: str) -> str:
        """Put a WhatsApp message on screen for approval. It is NOT sent by calling this.

        contact: a saved name from data/contacts.yaml or a phone number with country code. The draft
        appears as a card he can edit and send with a button. Say it is waiting on screen."""
        return _stage_message("whatsapp", contact, message)

    @mcp.tool()
    async def whatsapp_open_chat(contact: str) -> Image:
        """Open a WhatsApp chat and return a screenshot so you can read recent messages."""
        png = await _run(whatsapp.read_chat_screenshot, contact)
        return Image(data=png, format="png")

    @mcp.tool()
    def whatsapp_contacts() -> str:
        """Saved WhatsApp contacts (name -> phone). Add more in data/contacts.yaml."""
        return _j(whatsapp.contacts())


# ============================================================== memory
NOTES = DATA / "memory.md"


@mcp.tool()
def remember(fact: str = "", text: str = "") -> str:
    """Save a durable fact about the user or their preferences (e.g. "Mum's birthday is 3 March"). Read back with recall."""
    fact = fact or text  # text is accepted as an alias
    if not fact.strip():
        return "nothing to remember: pass the fact"
    with NOTES.open("a", encoding="utf-8") as f:
        f.write(f"- ({datetime.now():%Y-%m-%d}) {fact.strip()}\n")
    return "remembered"


@mcp.tool()
def recall() -> str:
    """Everything you have been told to remember."""
    return NOTES.read_text(encoding="utf-8") if NOTES.exists() else "nothing remembered yet"


# ============================================================== people
@mcp.tool()
def remember_person(name: str, relation: str = "", notes: str = "") -> str:
    """Record someone in the user's life: who they are and how they are connected.

    Use this whenever a new person comes up in conversation. relation is the connection
    ("girlfriend", "mum", "course mate", "colleague"); notes is anything
    worth keeping (what they study, where they live, shared plans). Recording someone also
    teaches the speech recogniser their name, so it stops mishearing it.
    """
    from .people import add as add_person
    ok, detail = add_person(name, relation, notes)
    return detail if ok else f"could not save: {detail}"


@mcp.tool()
def list_people() -> str:
    """Everyone you know about, with how they are connected to the user."""
    from .people import all as all_people
    return _j(all_people())


@mcp.tool()
def forget_person(name: str) -> str:
    """Remove someone. Only when the user explicitly asks."""
    from .people import forget as forget_person_
    return "forgotten" if forget_person_(name) else f"no one called {name!r} on file"


# ---------------------------------------------------------------------------------------
# Remote mode: when this process is the "hands" for a brain running on another machine (see
# atlas/config.py's LOCAL_DATA split and the Mac-Atlas plan in memory), the brain still
# needs to touch files here. Claude's own Read/Write/Edit/Bash are tied to wherever the brain
# process itself runs, so they can never reach a second machine -- these fill exactly that
# gap. Registered only in remote mode: the machine actually hosting the brain already has the
# native tools, and listing both would just be clutter.
REMOTE = "--remote" in sys.argv or bool(os.environ.get("ATLAS_REMOTE_TOOLS"))

if REMOTE:
    from pathlib import Path as _Path

    def _remote_path(path: str) -> _Path:
        p = _Path(path).expanduser()
        return p if p.is_absolute() else _Path.home() / p

    @mcp.tool()
    def read_file(path: str) -> str:
        """Read a text file on this machine. path: absolute, or relative to the home folder."""
        p = _remote_path(path)
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return f"no such file: {p}"
        except IsADirectoryError:
            return f"{p} is a directory, not a file"

    @mcp.tool()
    def write_file(path: str, content: str) -> str:
        """Create a file on this machine, or overwrite one completely. For a small change to an
        existing file, prefer edit_file -- this replaces the whole thing."""
        p = _remote_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"wrote {p}"

    @mcp.tool()
    def edit_file(path: str, old_text: str, new_text: str) -> str:
        """Replace one exact occurrence of old_text with new_text in an existing file on this
        machine. Fails if old_text appears zero times or more than once, so the match is
        unambiguous -- include enough surrounding context in old_text to make it unique."""
        p = _remote_path(path)
        try:
            text = p.read_text(encoding="utf-8")
        except FileNotFoundError:
            return f"no such file: {p}"
        n = text.count(old_text)
        if n == 0:
            return "old_text not found in the file"
        if n > 1:
            return f"old_text appears {n} times -- make it unique before editing"
        p.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return f"edited {p}"

    @mcp.tool()
    def delete_file(path: str) -> str:
        """Delete a file on this machine. Refuses directories."""
        p = _remote_path(path)
        try:
            p.unlink()
        except FileNotFoundError:
            return f"no such file: {p}"
        except IsADirectoryError:
            return f"{p} is a directory -- not deleting it"
        return f"deleted {p}"

    @mcp.tool()
    async def run_command(command: str, timeout: float = 60) -> str:
        """Run a shell command on this machine and return its combined output (last 8000 chars)."""
        try:
            proc = await asyncio.create_subprocess_shell(
                command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            text = out.decode("utf-8", "replace")
            return text[-8000:] if text else f"(exit {proc.returncode}, no output)"
        except asyncio.TimeoutError:
            return f"timed out after {timeout}s"


def _remote_main() -> None:
    """Serve these tools over the network instead of stdio, for the machine that is NOT hosting
    the brain. Bound to this machine's Tailscale address only -- never every interface -- plus a
    shared token so only the paired brain can call in: a file read/write/shell endpoint reachable
    from the wrong place is remote code execution, not a feature.
    """
    import secrets as _secrets
    import subprocess
    import uvicorn
    from starlette.responses import PlainTextResponse

    from .config import LOCAL_DATA
    token_file = LOCAL_DATA / "remote_tools.json"
    try:
        token = json.loads(token_file.read_text(encoding="utf-8"))["token"]
    except Exception:
        token = _secrets.token_urlsafe(32)
        token_file.write_text(json.dumps({"token": token}), encoding="utf-8")

    # The Mac App Store build of Tailscale does not put its CLI on PATH -- it lives inside the
    # app bundle -- so looking only for a bare "tailscale" fails on exactly the machine most
    # likely to be the second pair of hands.
    candidates = [["tailscale", "ip", "-4"],
                  ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
                  ["/usr/local/bin/tailscale", "ip", "-4"],
                  ["/opt/homebrew/bin/tailscale", "ip", "-4"]]
    ts_ip = ""
    for cmd in candidates:
        try:
            ts = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except Exception:
            continue
        ip = (ts.stdout or "").strip().splitlines()
        if ip and ip[0].count(".") == 3:
            ts_ip = ip[0].strip()
            break
    if not ts_ip:
        log.error("no Tailscale IP found -- refusing to bind to every interface. Install/start Tailscale first.")
        return

    # FastMCP's DNS-rebinding guard only allows Host headers of localhost/127.0.0.1 by default,
    # which a machine-to-machine call over its real Tailscale address will never match -- it is
    # meant to stop a malicious *webpage* reaching a localhost-bound server, not relevant here,
    # where the two real protections are the Tailscale boundary and the bearer token below.
    mcp.settings.transport_security = None
    inner = mcp.streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            given = headers.get(b"authorization", b"").decode("utf-8", "replace")
            if given != f"Bearer {token}":
                await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
                return
        await inner(scope, receive, send)

    port = int(os.environ.get("ATLAS_REMOTE_PORT") or 8766)
    log.info("remote tools serving on %s:%s (token in %s)", ts_ip, port, token_file)
    uvicorn.run(app, host=ts_ip, port=port, log_level="warning")


if __name__ == "__main__":
    if REMOTE:
        _remote_main()
    else:
        mcp.run()
