"""Wake-up and leave-on-time alarms for classes, set by code instead of by remembering to.

He asked for these on 22 Oct: an alarm 45 minutes before his first class each day, and one 20
minutes before every class so he leaves on time, ringing until he answers. Atlas first took that
as a rule to remember, which means it only happens if the brain is up, has a turn, and recalls
the rule -- and on the day it was set, no wake-up alarm was made at all. He is getting attendance
warnings, so this does not get to depend on a language model having a good morning.

Runs from the scheduler. It only ever adds alarms, and only where none is already within ten
minutes, so it coexists with any the brain or he sets by hand.
"""
from __future__ import annotations
import logging
import re
from datetime import datetime, timedelta

from .config import CONFIG

log = logging.getLogger("atlas.classalarms")

TIMETABLE = "personal timetable"   # the university feed; deadlines and personal events never match
WINDOW_HOURS = 36                  # far enough ahead that tomorrow's wake-up exists tonight
NEAR = timedelta(minutes=10)       # an alarm this close to the target counts as already set
KINDS = (("lecture", "lecture"), ("lab", "lab"), ("tutorial", "tutorial"), ("drop-in", "drop-in session"),
         ("seminar", "seminar"), ("workshop", "workshop"))


def _label(ev: dict, courses: list[dict]) -> str:
    """"Algorithms lecture" from a title like COMP394301 - COMP394301/LEC 2/01 <08-12>."""
    title = ev.get("title", "")
    mod = next((c.get("short") or c.get("name") for c in courses
                if c.get("code") and c["code"].lower() in title.lower()), "")
    hay = (ev.get("body", "") + " " + title).lower()
    kind = next((name for key, name in KINDS if key in hay), "class")
    return f"{mod} {kind}".strip() if mod else (f"{kind}" if kind != "class" else title[:40] or "class")


def _classes(events: list[dict]) -> list[tuple[datetime, datetime, dict]]:
    out = []
    for e in events:
        if TIMETABLE not in e.get("source", "").lower() or str(e.get("all_day")).lower() == "true":
            continue
        try:
            out.append((datetime.fromisoformat(e["start"][:16]), datetime.fromisoformat(e["end"][:16]), e))
        except (KeyError, ValueError):
            continue
    return sorted(out, key=lambda c: c[0])


# The wording of the alarms this module makes. Only alarms starting with these are ever cancelled:
# his own alarms -- including the plain "Time to wake up" the alarm tool defaults to -- are none of
# this module's business, so the wake text includes more than that.
LEAVE_TEXT = "Time to leave."
WAKE_TEXT = "Time to wake up. Your first class"


def stale(events: list[dict], alarms: list[tuple[str, datetime, str]], now: datetime) -> list[str]:
    """Ids of class alarms that should not ring. Pure, like plan().

    Two ways one goes wrong: it lands inside a class he is already in (leave-for-the-lab at 10:40
    during a 9-11 lecture), or the class it was for has been cancelled or moved. Only alarms in
    the class wording are judged, and only ones whose class would be inside the loaded window.
    """
    classes = _classes(events)
    if not classes:
        return []                                    # no timetable read: cancelling on silence would be a bug
    horizon = now + timedelta(hours=WINDOW_HOURS) - timedelta(minutes=90)
    out = []
    for rid, when, text in alarms:
        wake = text.startswith(WAKE_TEXT)
        if not (wake or text.startswith(LEAVE_TEXT)) or when <= now or when > horizon:
            continue
        # A shifted alarm still has its class soon after it; a cancelled or moved one does not.
        reach = timedelta(minutes=90 if wake else 45)
        mid_class = any(s <= when < e for s, e, _ in classes)
        class_follows = any(when < s <= when + reach for s, _, _ in classes)
        if mid_class or not class_follows:
            out.append(rid)
    return out


def plan(events: list[dict], alarms: list[datetime], now: datetime, courses: list[dict],
         wake: int = 45, leave: int = 20) -> list[tuple[datetime, str]]:
    """What alarms are missing. Pure: no clock, no storage, so it can be checked on its own."""
    classes = _classes(events)

    out: list[tuple[datetime, str]] = []
    have = list(alarms)

    def want(when: datetime, text: str) -> None:
        if when > now + timedelta(minutes=1) and not any(abs(a - when) <= NEAR for a in have):
            out.append((when, text))
            have.append(when)

    first_of_day: set = set()
    prev_end = None
    for start, end, e in classes:
        label = _label(e, courses)
        where = (e.get("location") or "").split("(")[0].strip()
        if start.date() not in first_of_day:
            first_of_day.add(start.date())
            want(start - timedelta(minutes=wake), f"{WAKE_TEXT} today is {label} at {start:%H:%M}.")
        # Back to back: if the last class is still running at leave-time, he is already where he
        # needs to be, and an alarm would ring in the middle of it.
        leave_at = start - timedelta(minutes=leave)
        if not (prev_end and prev_end > leave_at):
            want(leave_at, f"{LEAVE_TEXT} {label.capitalize()} in {leave} minutes" + (f", {where}." if where else "."))
        prev_end = max(prev_end, end) if prev_end else end
    return out


def ensure() -> int:
    """Set whatever is missing. Returns how many alarms it added."""
    cfg = CONFIG.get("class_alarms", {}) or {}
    if not cfg.get("enabled", True):
        return 0
    from . import courses as _courses
    from . import reminders as rem
    from .config import DATA
    from .integrations import calendars as cal

    now = datetime.now()
    # He can switch these off for a stretch: data/class_alarms_paused_until holds a date or datetime.
    try:
        until = datetime.fromisoformat((DATA / "class_alarms_paused_until").read_text().strip())
    except (OSError, ValueError):
        until = None
    if until and now < until:
        gone = 0
        for r in rem.list_all():
            text = r.get("text", "")
            if r.get("mode") == "alarm" and text.startswith((WAKE_TEXT, LEAVE_TEXT)) and rem.cancel(r["id"]):
                gone += 1
        return gone
    try:
        events = cal.upcoming(start=now, end=now + timedelta(hours=WINDOW_HOURS), max_age=600)
    except Exception:
        log.debug("class alarms: calendars unavailable", exc_info=True)
        return 0                                        # no calendar, no guessing
    def current() -> list[tuple[str, datetime, str]]:
        out = []
        for r in rem.list_all():
            if r.get("mode") == "alarm":
                try:
                    out.append((r["id"], datetime.fromisoformat(r["when"][:16]), r.get("text", "")))
                except (KeyError, ValueError):
                    pass
        return out

    # Remove what should not ring first, so a moved class gets its new alarm in the same pass
    # rather than being treated as already covered by the old one.
    gone = 0
    alarms = current()
    for rid in stale(events, alarms, now):
        text = next(t for i, _, t in alarms if i == rid)
        if rem.cancel(rid):
            gone += 1
            log.info("class alarm cancelled (mid-class, or its class moved or was cancelled): %s", text[:80])

    added = plan(events, [w for _, w, _ in current()], now, _courses.all_courses(with_progress=False),
                 int(cfg.get("wake_minutes", 45)), int(cfg.get("leave_minutes", 20)))
    for when, text in added:
        rem.add(text, when, mode="alarm")
        log.info("class alarm set for %s: %s", when.strftime("%a %H:%M"), text)
    return len(added) + gone


if __name__ == "__main__":
    # A self-check that needs no calendar: python -m atlas.classalarms
    t = lambda s: datetime.fromisoformat(s)
    tt = "google:University of Leeds - Personal timetable: Karan"
    ev = lambda s, e, title: {"source": tt, "start": s, "end": e, "title": title, "location": "Roger Stevens LT 02 (7M.02)", "body": "Activity/Session Type: Lecture"}
    courses = [{"code": "COMP3943", "short": "Algorithms"}]
    now = t("2026-10-22T20:00")
    evs = [ev("2026-10-23T09:00", "2026-10-23T11:00", "COMP394301 - LEC"),
           ev("2026-10-23T11:00", "2026-10-23T13:00", "COMP394301 - LAB"),       # back to back
           ev("2026-10-23T15:00", "2026-10-23T16:00", "COMP394301 - TUT"),
           {"source": "google:me@gmail.com", "start": "2026-10-23T14:00", "end": "2026-10-23T15:00", "title": "DEADLINE 2pm"}]
    got = plan(evs, [], now, courses)
    times = [w.strftime("%H:%M") for w, _ in got]
    assert times == ["08:15", "08:40", "14:40"], times            # wake, leave 9:00, leave 15:00 -- none at 10:40
    assert not any("DEADLINE" in x for _, x in got)
    assert plan(evs, [t("2026-10-23T08:15"), t("2026-10-23T08:40"), t("2026-10-23T14:40")], now, courses) == []
    assert plan(evs, [t("2026-10-23T08:20")], now, courses)[0][0] != t("2026-10-23T08:15")  # within 10 min: already set
    # reconciliation
    mk = lambda rid, when, text: (rid, t(when), text)
    leave = "Time to leave. Algorithms lecture in 20 minutes."
    A = [mk("mid", "2026-10-23T10:40", leave),                       # rings inside the 9-11 lecture
         mk("ok", "2026-10-23T08:40", leave),                        # 20 min before the 9:00 lecture
         mk("shifted", "2026-10-23T08:30", leave),                   # he moved it earlier: class still follows
         mk("orphan", "2026-10-23T12:00", leave),                    # no class starts within 45 minutes
         mk("wake", "2026-10-23T08:15", WAKE_TEXT + " today is X at 09:00."),
         mk("hand", "2026-10-23T10:40", "Time to wake up"),          # his own alarm, same minute as one of ours
         mk("hand2", "2026-10-23T12:00", "Call mum")]
    got = set(stale(evs, A, now))
    assert got == {"mid", "orphan"}, got
    assert stale([], A, now) == []                                     # no timetable read: never cancel on silence
    print("class alarm planning and reconciliation: all checks pass", times, sorted(got))
