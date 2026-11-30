"""Answers that never need the model.

A round trip to Claude costs two to five seconds and a slice of the usage limit. A good share of
what you actually say to an assistant all day does not need any of that: the time, a timer, "mute
yourself", "how long left". Those are answered here, in single-digit milliseconds, and the brain
never hears about them.

The bar for putting something in here is high, and deliberately so: the match has to be
unambiguous, because a wrong local answer is far worse than a slow correct one. Anything with a
hint of nuance -- anything with "and", a question inside a question, or wording these patterns do
not recognise outright -- returns None and goes to the brain as usual.
"""
from __future__ import annotations
import logging
import re
from datetime import datetime, timedelta

log = logging.getLogger("atlas.quick")

# Filler that can be stripped without changing the meaning of a short command.
_POLITE = re.compile(r"^(hey |ok |okay |please |can you |could you |would you |will you |atlas,? )+|"
                     r"( please| for me| atlas)+[.?!]*$", re.I)
_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
        "eight": 8, "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40,
        "forty-five": 45, "fortyfive": 45, "fifty": 50, "sixty": 60, "ninety": 90, "half": 0.5}


def _clean(text: str) -> str:
    t = (text or "").strip()
    prev = None
    while t != prev:                       # strip stacked politeness: "hey atlas, can you please..."
        prev = t
        t = _POLITE.sub("", t).strip()
    return t.strip(" .,!?")


def _spoken_time(now: datetime) -> str:
    """12-hour, the way a person says it, because this gets read aloud."""
    h24, m = now.hour, now.minute
    h = h24 % 12 or 12
    part = "in the morning" if h24 < 12 else ("in the afternoon" if h24 < 18 else "in the evening")
    if m == 0:
        return f"{h} o'clock {part}"
    if m == 15:
        return f"quarter past {h} {part}"
    if m == 30:
        return f"half past {h} {part}"
    if m == 45:
        return f"quarter to {(h % 12) + 1} {part}"
    return f"{h}:{m:02d} {'am' if h24 < 12 else 'pm'}"


def _duration(text: str) -> float | None:
    """Minutes, from "5", "five", "an hour and a half", "90 seconds"."""
    t = text.lower()
    total = 0.0
    found = False
    # "half an hour" and "an hour and a half" both put a bare "half" next to a unit, which the
    # unit scan below would otherwise read as "an hour". Both are taken out first.
    m = re.search(r"\bhalf (?:an?|a) (hour|hr|minute|min)\b", t)
    if m:
        total += 30 if m.group(1).startswith("h") else 0.5
        found = True
        t = re.sub(r"\bhalf (?:an?|a) (?:hour|hr|minute|min)s?\b", " ", t)
    if re.search(r"\band a half\b", t):
        total += 30 if re.search(r"\bhours?\b|\bhrs?\b|\bh\b", t) else 0.5
        found = True
        t = re.sub(r"\band a half\b", " ", t)
    for value, unit in re.findall(r"(\d+(?:\.\d+)?|[a-z-]+)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", t):
        try:
            n = float(value)
        except ValueError:
            n = _NUM.get(value)
            if n is None:
                continue
        found = True
        if unit.startswith(("hour", "hr", "h")):
            total += n * 60
        elif unit.startswith(("sec", "s")):
            total += n / 60
        else:
            total += n
    return total if found and total > 0 else None


def answer(text: str, core) -> str | None:
    """A complete spoken reply, or None to let the brain handle it.

    `core` is the running Core: needed for the few of these that change something (a timer, the
    mute switch) rather than just reading state back.
    """
    t = _clean(text).lower()
    if not t or len(t.split()) > 9:        # anything wordy is not one of these
        return None
    now = datetime.now()

    # ---------------------------------------------------------------- time and date
    if re.fullmatch(r"(what'?s |what is |tell me )?(the )?time( is it)?|what time is it( now)?", t):
        return f"It's {_spoken_time(now)}, sir."
    if re.fullmatch(r"(what'?s |what is |tell me )?(the )?date( is it)?|what'?s today'?s date|what day is it( today)?", t):
        return f"It's {now.strftime('%A the ')}{_ordinal(now.day)} of {now.strftime('%B')}, sir."
    if re.fullmatch(r"what year is it|what'?s the year", t):
        return f"{now.year}, sir."

    # ---------------------------------------------------------------- timers
    m = re.fullmatch(r"(set |start |put )?(a |an )?timer (for |of )?(.+)", t)
    if m:
        mins = _duration(m.group(4))
        if mins:
            from . import reminders as rem
            when = now + timedelta(minutes=mins)
            rem.add("your timer is up", when)
            return f"Timer set for {_say_minutes(mins)}, sir."
    m = re.fullmatch(r"(set |start )?(a )?(\d+|[a-z-]+)[- ](minute|min|hour|second)s? timer", t)
    if m:
        mins = _duration(f"{m.group(3)} {m.group(4)}")
        if mins:
            from . import reminders as rem
            rem.add("your timer is up", now + timedelta(minutes=mins))
            return f"Timer set for {_say_minutes(mins)}, sir."

    # ---------------------------------------------------------------- the voice switch
    if re.fullmatch(r"(be )?(quiet|silent)|mute( yourself)?|stop talking|shut up", t):
        core.set_voice_muted(True)
        return "Muted, sir."
    if re.fullmatch(r"unmute( yourself)?|you can talk( again)?|speak( again| up)?|voice on", t):
        core.set_voice_muted(False)
        return "Voice back on, sir."

    # ---------------------------------------------------------------- what is pending
    if re.fullmatch(r"(what|which|any)( are)?( my| the)? (timers?|reminders?|alarms?)( do i have| are set| left)?", t):
        from . import reminders as rem
        soon = []
        for r in rem.list_all():
            try:
                left = (datetime.fromisoformat(r["when"]) - now).total_seconds() / 60
            except Exception:
                continue
            # Only what is imminent. A reminder three months out is not what "any timers left?"
            # is asking about, and reading the whole list back is worse than saying nothing.
            if 0 < left <= 12 * 60:
                soon.append((left, r.get("text", "")))
        if not soon:
            return "Nothing due in the next few hours, sir."
        soon.sort()
        parts = []
        for left, label in soon[:3]:
            generic = label.strip().lower() in ("your timer is up", "timer", "")
            parts.append(f"a timer in {_say_minutes(left)}" if generic else f"{label} in {_say_minutes(left)}")
        line = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
        more = len(soon) - len(parts)
        return f"You've got {line}, sir." + (f" And {more} more later on." if more > 0 else "")
    return None


def _say_minutes(mins: float) -> str:
    # Under two minutes, seconds are what a person would say: "90 seconds", not "2 minutes".
    if mins < 2:
        secs = round(mins * 60)
        if secs == 60:
            return "a minute"
        if secs == 90:
            return "a minute and a half"
        return f"{secs} seconds"
    if mins < 60:
        n = round(mins)
        return "a minute" if n == 1 else f"{n} minutes"
    hours, rest = divmod(round(mins), 60)
    h = "an hour" if hours == 1 else f"{hours} hours"
    return h if not rest else f"{h} and {rest} minutes"


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"
