"""Proactive Atlas: spoken reminders, meeting heads-ups, and the morning brief. No wake word needed."""
from __future__ import annotations
import asyncio
import logging
import time
from functools import partial
from datetime import datetime, timedelta

from .bus import BUS
from .config import CONFIG, DATA
from .notify import notify_phone
from .integrations import weather
from . import presence
from . import reminders as rem

log = logging.getLogger("atlas.scheduler")


def _fmt_time(iso: str) -> str:
    try:
        return datetime.strptime(iso[:16], "%Y-%m-%dT%H:%M").strftime("%I:%M %p").lstrip("0").lower()
    except ValueError:
        return iso


def _event_card(e: dict, kind: str = "") -> dict:
    """Structured NEXT UP card for the Intelligence panel."""
    start = datetime.strptime(e["start"], "%Y-%m-%dT%H:%M")
    day = "Today" if start.date() == datetime.now().date() else start.strftime("%a %d %b")
    facts = []
    if e.get("location"):
        facts.append(f"Where: {e['location']}")
    if e.get("attendees"):
        facts.append(f"With: {e['attendees'][:120]}")
    if e.get("organizer"):
        facts.append(f"Organiser: {e['organizer']}")
    src = e.get("source", "")
    facts.append(f"Calendar: {src.split(':', 1)[-1] if ':' in src else src}")
    lines = [ln.strip() for ln in (e.get("body") or "").splitlines() if ln.strip()][:2]
    return {"type": "card", "id": "next_meeting", "kicker": "next up", "icon": "calendar", "title": e["title"],
            "subtitle": day, "highlight": f"{_fmt_time(e['start'])} – {_fmt_time(e['end'])}" if e.get("end") else _fmt_time(e["start"]),
            "facts": facts, "lines": lines, "kind": kind,
            "footer": "starts soon" if kind == "alert" else "", "footer_icon": "clock"}


def _weather_status(w: dict) -> dict:
    now, today, nxt = w["now"], w["today"], w["next_hours"]
    lines = [f"{now['temp_c']:.0f}°C, {now['conditions']}", f"High {today['high_c']:.0f}, low {today['low_c']:.0f}, sunset {today['sunset']}"]
    if nxt["likely_rain_at"]:
        lines.append(f"Rain likely around {nxt['likely_rain_at'][0]} ({nxt['max_rain_chance']}% chance)")
    else:
        lines.append("No rain expected" if nxt["max_rain_chance"] < 30 else f"Small chance of rain ({nxt['max_rain_chance']}%)")
    if w["umbrella_recommended"]:
        lines.append("Take an umbrella")
    return {"type": "status", "id": "weather", "title": f"Weather · {w['city']}", "chip": f"{now['temp_c']:.0f}°C {now['conditions']}",
            "lines": lines, "alert": bool(w["umbrella_recommended"])}


class Scheduler:
    def __init__(self, core) -> None:
        self.core = core
        self.cfg = CONFIG.get("proactive", {})
        self._announced: set[str] = set()
        self._last_brief_date: str | None = None
        # Kept on disk: catch-up runs the latest missed slot, and a restart must not mistake one
        # already done for one missed.
        try:
            self._last_minerva_date: str | None = (DATA / "minerva_last.txt").read_text(encoding="utf-8").strip() or None
        except OSError:
            self._last_minerva_date = None
        self._last_mac_nudge: str | None = None
        self._task: asyncio.Task | None = None
        self._last_heal = 0.0
        self._was_home: bool | None = None
        self._last_network_brief: str | None = None
        self._brief_hour = int(self.cfg.get("network_brief_hour", 19))
        self._weather_up = False                 # a rain card of ours is on the board
        self._weather_at = 0.0                   # when the weather was last fetched

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        await asyncio.sleep(5)
        tick = 0
        while True:
            try:
                await self._unstick_state()
                await self._watches(tick)
                await self._due_reminders()
                await self._habits()
                await asyncio.get_running_loop().run_in_executor(None, presence.refresh_if_changed)
                if tick % 6 == 0:          # every 3 minutes
                    await self._meeting_heads_up()
                    await self._deadline_nudges()
                    await self._standing_status(tick)
                await self._morning_brief()
                await self._minerva_check()
                await self._chief_check()
                if tick % 20 == 0:         # every ~10 minutes
                    await self._mac_sync()
                    await self._plans()
                    await self._class_alarms()
                await self._self_heal()
            except Exception:
                log.exception("scheduler tick failed")
            tick += 1
            await asyncio.sleep(30)

    async def _self_heal(self) -> None:
        """Pick up one logged bug and let the mechanic fix it, when Atlas is idle. On a verified fix, restart."""
        cfg = CONFIG.get("selfheal", {})
        if not (cfg.get("enabled", True) and cfg.get("auto_fix", True)):
            return
        if self.core.brain.busy or self.core.voice.speaking.is_set():
            return                                  # never repair mid-conversation
        if time.time() - self._last_heal < float(cfg.get("cooldown_seconds", 120)):
            return
        from . import selfheal
        bug = await asyncio.get_running_loop().run_in_executor(None, selfheal.next_open_bug)
        if not bug:
            return
        self._last_heal = time.time()
        log.info("self-heal: attempting bug %s (%s)", bug["id"], bug["tool"])
        fixed = await selfheal.run_mechanic(bug)
        if fixed:
            BUS.emit({"type": "toast", "text": "SELF-REPAIR APPLIED · RESTARTING"})
            await asyncio.sleep(1)
            self.core.request_restart(f"applied fix for {bug['tool']}")

    # Longest any state can legitimately last: a recording is capped, and a turn is watchdogged
    # by the brain, so anything past these means whatever owned the state is gone.
    STATE_LIMITS = {"listening": 90, "transcribing": 120, "speaking": 600, "thinking": 900, "working": 900}

    async def _unstick_state(self) -> None:
        """Clear a state nothing is refreshing any more.

        The HUD saying "LISTENING" when the microphone is doing nothing is worse than saying
        nothing at all: it is the one thing on screen you are meant to be able to trust. A state
        can be stranded when the audio device is pulled mid-recording, or a turn dies without
        unwinding, so this is the backstop that puts it right.
        """
        limit = self.STATE_LIMITS.get(BUS.state)
        if not limit:
            return
        age = time.time() - getattr(BUS, "state_since", time.time())
        if age < limit:
            return
        if BUS.state in ("thinking", "working") and self.core.brain.busy:
            return                      # genuinely still running; the brain's own watchdog owns it
        if BUS.state == "speaking" and self.core.voice.speaking.is_set():
            return
        log.warning("state %r stuck for %.0fs with nothing driving it; clearing", BUS.state, age)
        BUS.go_idle(force=True)

    async def _watches(self, tick: int) -> None:
        """Rules that fire on something happening rather than on the clock.

        Polled every few minutes rather than every tick: it reads mailboxes and calendars, and
        nothing here is urgent enough to justify hammering them.
        """
        if tick % 10 != 0:                      # every ~5 minutes
            return
        from . import watch
        try:
            hits = await asyncio.get_running_loop().run_in_executor(None, watch.poll)
        except Exception:
            log.warning("watch poll failed", exc_info=True)
            return
        for hit in hits[:3]:
            line = watch.describe(hit)
            log.info("watch %s fired: %s", hit["rule"], line[:70])
            BUS.emit({"type": "card", "id": f"watch_{hit['rule']}_{abs(hash(hit['id'])) % 9999}",
                      "kicker": "you asked to know", "icon": "mail" if hit["kind"] == "mail" else "calendar",
                      "title": hit.get("subject") or hit.get("title") or line,
                      "subtitle": hit.get("from") or hit.get("where") or "",
                      "kind": "alert"})
            await self._say_habit(line)

    async def _due_reminders(self) -> None:
        for r in rem.pop_due():
            text = r["text"]
            alarm = r.get("mode") == "alarm"
            log.info("%s due: %s", "alarm" if alarm else "reminder", text)
            BUS.emit({"type": "headline", "text": "Alarm" if alarm else "Reminder", "sub": text})
            BUS.emit({"type": "card", "id": f"rem-{r['id']}", "kicker": "alarm" if alarm else "reminder",
                      "title": text, "body": datetime.now().strftime("%H:%M"), "kind": "alert",
                      "icon": "alert" if alarm else "reminder"})
            if alarm:
                # keeps ringing, and pushes to the phone urgently, until the user answers
                self.core.start_alarm(text)
            else:
                await self.core.announce(f"Reminder, sir: {text}", push=True, title="Reminder")

    async def _habits(self) -> None:
        """Ask about each daily habit in the morning; if it is not done, ask again when he is next home."""
        from . import habits, places, presence
        now = datetime.now()
        here = places.where_am_i()
        known = bool(here.get("known")) and not here.get("stale")
        home = bool(here.get("place") and (here.get("kind") or "").lower() == "home")
        arrived = home and self._was_home is False
        if known:
            self._was_home = home
        woke_at = presence.track_wake(now)
        idle_limit = float(self.cfg.get("idle_minutes") or 10) * 60
        active = presence.laptop_idle_seconds() < idle_limit
        # A habit is marked asked before it is spoken, so one failed announcement must not strand the rest.
        for h in habits.due_asks(now, woke_at, active):
            BUS.emit(self._habit_card(h))
            await self._say_habit(f"Time for your {h['text']}, sir. Tell me once it's done, or say later "
                                  "and I'll remind you when you're home.")
        habits.give_up(now)
        for h in habits.home_reminders(now, arrived, home or not known):
            BUS.emit(self._habit_card(h, reminder=True))
            await self._say_habit(f"Reminder, sir: you still haven't done your {h['text']}.")
        self._sync_habit_cards()
        await self._network_brief(now, arrived)

    async def _network_brief(self, now: datetime, arrived: bool) -> None:
        """Who he owes a message, said once when he walks in rather than at a fixed hour.

        Walking through the door is the moment he can actually act on it; nine in the morning is
        not. Falls back to a fixed evening hour on a day he never left, so nothing is lost when he
        is in all day or has no location set up.
        """
        from . import network
        evening = now.hour == self._brief_hour and self._last_network_brief != now.strftime("%Y-%m-%d")
        if not (arrived or evening):
            return
        if not network.has_anything(now):
            return
        self._last_network_brief = now.strftime("%Y-%m-%d")
        b = network.brief(now)
        lines = []
        for o in b["overdue"][:3]:
            weeks = o["days_since"] // 7
            span = f"{weeks} weeks" if weeks >= 2 else f"{o['days_since']} days"
            lines.append(f"It's been {span} since you spoke to {o['name']}.")
        for f in b["follow_ups"][:3]:
            lines.append(f"You wanted to {f['text']} with {f['name']}.")
        if not lines:
            return
        opener = "Welcome home, sir." if arrived else "A few people, sir."
        await self._say_habit(opener + " " + " ".join(lines))
        BUS.emit({"type": "card", "id": "network_brief", "kicker": "your people",
                  "title": "Worth a message", "icon": "person",
                  "items": [{"title": o["name"], "sub": f"{o['days_since']} days since you spoke",
                             "status": "overdue"} for o in b["overdue"][:5]]
                           + [{"title": f["name"], "sub": f["text"], "status": "follow up"}
                              for f in b["follow_ups"][:5]]})

    def _habit_card(self, h: dict, reminder: bool = False) -> dict:
        """A habit shows in the Intelligence panel only while it is being pointed out: from the nudge until it is done."""
        text = h["text"][:1].upper() + h["text"][1:]
        return {"type": "card", "id": f"habit_{h['name'].lower()}", "kicker": "habit", "icon": "task", "title": text,
                "highlight": "Still not done" if reminder else "Not done yet",
                "lines": ["Tell me once it's done, or say later and I'll remind you when you're home."],
                "kind": "alert" if reminder else "", "day": datetime.now().strftime("%Y-%m-%d")}

    def _sync_habit_cards(self) -> None:
        """Take a habit's card down once it is done, or when it is left over from another day."""
        from . import habits
        today = datetime.now().strftime("%Y-%m-%d")
        by_name = {h["name"].lower(): h for h in habits.list_all()}
        for cid, c in list(BUS.cards.items()):
            if cid.startswith("habit_") and "day" in c:          # only our own nudge cards, never one made from a request
                h = by_name.get(cid[len("habit_"):])
                if h is None or h.get("done") == today or c.get("day") != today:
                    BUS.emit({"type": "card", "id": cid, "remove": True})

    async def _say_habit(self, text: str) -> None:
        try:
            await self.core.announce(text, push=True, title="Habit")
        except Exception:
            log.exception("habit announcement failed")

    async def _meeting_heads_up(self) -> None:
        mins = int(self.cfg.get("meeting_heads_up_minutes") or 0)
        if not mins:
            return
        from .integrations import calendars
        now = datetime.now()
        # background poll: a few minutes of staleness is fine for spotting the next meeting, and it saves
        # hammering Google, iCloud and Outlook every few minutes all day
        events = await asyncio.get_running_loop().run_in_executor(
            None, partial(calendars.upcoming, now, now + timedelta(hours=12), max_age=240))
        nxt = None
        for e in events:
            if e.get("all_day") or len(e["start"]) < 16:
                continue
            start = datetime.strptime(e["start"], "%Y-%m-%dT%H:%M")
            key = f"{e['title']}@{e['start']}"
            delta = (start - now).total_seconds() / 60
            if nxt is None and delta > -1:
                nxt = e
            if key in self._announced or delta > mins or delta < mins - 4:
                continue
            self._announced.add(key)
            where = f" in {e['location']}" if e.get("location") else ""
            msg = f"Heads up: {e['title']} starts in {max(1, round(delta))} minutes{where}."
            BUS.emit(_event_card(e, kind="alert"))
            await self.core.announce(msg, push=True, title="Meeting soon")
        if nxt:
            card = _event_card(nxt)
            if BUS.cards.get("next_meeting", {}).get("highlight") != card["highlight"] or BUS.cards.get("next_meeting", {}).get("title") != card["title"]:
                BUS.emit(card)
        elif "next_meeting" in BUS.cards:
            BUS.emit({"type": "card", "id": "next_meeting", "remove": True})

    # ------------------------------------------------------------------ top-bar status
    # Weather, habits, connections and recent changes live in the top bar (click a chip for the detail). The Intelligence
    # panel is only for cards made from a request, so none of this goes there. Each entry is dropped when it has nothing to say.
    async def _standing_status(self, tick: int) -> None:
        # Weather moves slowly: every ten minutes. By the clock, not by tick number: this method is
        # only called on every sixth tick, so a test of `tick % 20` could only be true on every
        # sixtieth -- once in half an hour, and later still when a slow iteration stretched the ticks.
        due = time.time() - self._weather_at >= 600
        if due:
            self._weather_at = time.time()
        await self.refresh_status(refresh_weather=due)

    async def refresh_status(self, refresh_weather: bool = True) -> None:
        """Recompute the top-bar status (weather, habits, connections, recent changes) and push it out.

        Shared by the periodic tick and the on-demand refresh button, so pressing the button gives
        exactly what the next tick would have shown, just without the wait.
        """
        loop = asyncio.get_running_loop()
        if refresh_weather:
            try:
                w = await loop.run_in_executor(None, weather.forecast, 12)
                BUS.emit(_weather_status(w))
                await self._surface_weather(w)
            except Exception:
                log.debug("weather status failed", exc_info=True)
        for build in (self._habits_status, self._health_status, self._changes_status, self._health_alert):
            try:
                ev = await loop.run_in_executor(None, build)
                if ev:
                    BUS.emit(ev)
            except Exception:
                log.debug("status update failed", exc_info=True)

    async def _surface_weather(self, w: dict) -> None:
        """Weather is not a standing card. It goes up in the Intelligence panel, and is mentioned once, when rain is
        due within a few hours (or is falling now), and comes down when that has passed."""
        now = datetime.now()
        rain_words = ("rain", "drizzle", "shower", "thunder", "snow")
        raining = any(x in w["now"]["conditions"] for x in rain_words)
        soon = next((t for t in w["next_hours"]["likely_rain_at"] if (int(t[:2]) - now.hour) % 24 <= 3), None)
        if not (raining or soon):
            if self._weather_up:
                BUS.emit({"type": "card", "id": "weather_alert", "remove": True})
                self._weather_up = False
            return
        at = datetime.strptime(soon, "%H:%M").strftime("%I:%M %p").lstrip("0").lower() if soon else ""
        title = "Raining now" if raining else "Rain coming"
        BUS.emit({"type": "card", "id": "weather_alert", "kicker": "worth knowing", "icon": "weather", "title": title,
                  "highlight": w["now"]["conditions"].capitalize() + f", {w['now']['temp_c']:.0f}°C" if raining else f"Around {at}",
                  "lines": [w["summary"]] + (["Take an umbrella"] if w["umbrella_recommended"] else []), "kind": "alert"})
        self._weather_up = True
        # Once a day is what he asked for, and "a day" has to survive a restart: the old guard was an
        # in-memory set keyed per rain window, so it was forgotten every time Atlas restarted (often)
        # and spoke again for each new rain hour. The card stays up all the same; this is only the voice.
        told = DATA / "rain_told.txt"
        today = f"{now:%Y-%m-%d}"
        already = told.exists() and told.read_text(encoding="utf-8").strip() == today
        if not already and 7 <= now.hour < 22:                         # never wake him to say it
            try:
                told.write_text(today, encoding="utf-8")
            except OSError:
                log.debug("could not record the rain announcement", exc_info=True)
            say = "It's raining, sir." if raining else f"Rain is likely around {at.replace(':00', '')}, sir."
            await self.core.announce(say + (" You may want an umbrella." if w["umbrella_recommended"] else ""), push=True, title="Weather")

    def _health_alert(self) -> dict:
        """A calendar that has been silent for twenty minutes is worth pointing out; a blip is not."""
        from .integrations import calendars
        names = {"google": "Google calendar", "icloud": "iCloud calendar", "outlook": "Outlook calendar"}
        now = time.time()
        down = [names.get(k, k) for k, h in calendars.HEALTH.items() if h.get("since") and now - h["since"] > 20 * 60]
        if not down:
            return {"type": "card", "id": "health_alert", "remove": True}
        return {"type": "card", "id": "health_alert", "kicker": "worth knowing", "icon": "alert", "kind": "alert",
                "title": "Not answering", "highlight": ", ".join(down),
                "lines": ["Events from these may be missing until they reconnect."]}

    def _habits_status(self) -> dict:
        from . import habits
        today = datetime.now().strftime("%Y-%m-%d")
        items = habits.list_all()
        if not items:
            return {"type": "status", "id": "habits", "remove": True}
        done = sum(1 for h in items if h.get("done") == today)
        return {"type": "status", "id": "habits", "title": "Habits today", "chip": f"HABITS {done}/{len(items)}",
                "lines": [f"{h['text'][:1].upper() + h['text'][1:]}: " + ("done" if h.get("done") == today else "later" if h.get("pending_home") else "not yet")
                          for h in items]}

    def _health_status(self) -> dict:
        from .integrations import calendars
        from . import places
        now = time.time()

        def ago(t: float) -> str:
            m = max(0, round((now - t) / 60))
            return "just now" if m < 1 else f"{m} min ago" if m < 90 else f"{round(m / 60)} h ago"

        lines, problems = [], 0
        names = {"google": "Google calendar", "icloud": "iCloud calendar", "outlook": "Outlook calendar"}
        grace = 90  # one failed poll can be a passing network blip; only flag it once it's stayed down a bit
        for src, h in sorted(calendars.HEALTH.items()):
            label = names.get(src, src)
            failing = h.get("err") and (not h.get("ok") or h["err"] > h["ok"])
            if failing and now - h["since"] > grace:
                problems += 1
                lines.append(f"{label}: not answering since {ago(h['since'])}" + (f" ({h['msg']})" if h.get("msg") else ""))
            elif h.get("ok"):
                lines.append(f"{label}: synced {ago(h['ok'])}")
        here = places.where_am_i()
        lines.append("Phone location: " + ("no fix yet" if not here.get("known") else f"last fix {ago(now - (here.get('minutes_ago') or 0) * 60)}"))
        lines.append("Phone page: " + ("open" if presence.phone_clients else "not open"))
        lines.append("Microphone: " + ("listening" if self.core.listening else "off"))
        return {"type": "status", "id": "health", "title": "Connections", "chip": f"{problems} ISSUE{'S' if problems > 1 else ''}" if problems else "",
                "lines": lines, "alert": problems > 0}

    def _changes_status(self) -> dict:
        from . import changes
        rows = changes.recent(6)
        if not rows:
            return {"type": "status", "id": "changes", "remove": True}
        today = datetime.now().strftime("%Y-%m-%d")
        lines = []
        for r in rows:
            at = datetime.strptime(r["at"], "%Y-%m-%dT%H:%M")
            when = at.strftime("%I:%M %p").lstrip("0").lower() if r["at"][:10] == today else at.strftime("%a %d %b")
            lines.append(f"{when} · {r['text']}")
        return {"type": "status", "id": "changes", "title": "Recent changes", "chip": "", "lines": lines}

    async def _deadline_nudges(self) -> None:
        """Say each deadline aloud as it closes in: three days, a day, and three hours ahead."""
        from . import student
        for line in await asyncio.get_running_loop().run_in_executor(None, student.due_nudges):
            BUS.emit({"type": "toast", "text": "DEADLINE"})
            await self.core.announce(f"Deadline, sir: {line}", push=True, title="Deadline")

    async def _morning_brief(self) -> None:
        at = self.cfg.get("morning_brief")
        if not at:
            return
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if self._last_brief_date == today:
            return
        hh, mm = (int(x) for x in str(at).split(":"))
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now < target or now > target + timedelta(minutes=20):
            if now > target + timedelta(minutes=20):
                self._last_brief_date = today   # missed it (laptop was asleep); skip rather than brief at 3 pm
            return
        self._last_brief_date = today
        log.info("running morning brief")
        from . import presence
        speak = presence.should_speak()
        umbrella = "Check the weather and tell me whether I need an umbrella. " if self.cfg.get("umbrella_check", True) else ""
        delivery = ("Speak it naturally in under 45 seconds, then push a two-line summary to my phone." if speak else
                    "The user is away from the laptop, so nothing you write will be spoken: keep the text to a phone-sized summary "
                    "and push it with notify_phone as a single notification.")
        prompt = ("[PROACTIVE] Good morning brief. " + umbrella +
                  "Then today's calendar across all accounts, anything unread and important in my inboxes, "
                  "Apple Reminders due today, and any coursework deadlines in the next week (list_deadlines). "
                  "Also check my university course portal for anything new on my modules since yesterday -- announcements, uploaded "
                  "material, changed deadlines -- and mention it only if there's something worth knowing; say "
                  "nothing new rather than padding it out if there isn't. Set the headline to 'Morning Brief' and a weather card and a next-meeting card. "
                  + delivery)
        await self.core.handle_utterance(prompt, source="scheduler", speak=speak)

    async def _mac_sync(self) -> None:
        """Copy any module-folder file that changed here across to the MacBook, quietly."""
        from . import macsync
        try:
            await macsync.sync()
        except Exception:
            log.debug("mac sync skipped (Mac unreachable?)", exc_info=True)
        today = datetime.now().strftime("%Y-%m-%d")
        if macsync._hands() and macsync.changed_files(macsync._last_sync()) and self._last_mac_nudge != today:
            self._last_mac_nudge = today     # files still waiting after the attempt: the Mac is closed or asleep
            from .notify import notify_phone
            notify_phone("New module files are waiting. Open your MacBook so I can copy them over.", "Atlas")

    async def _class_alarms(self) -> None:
        """Wake-up and leave-on-time alarms for classes. In code, because a remembered rule only
        fires if the brain is up and recalls it; see classalarms.py."""
        from . import classalarms
        try:
            await asyncio.get_running_loop().run_in_executor(None, classalarms.ensure)
        except Exception:
            log.warning("class alarms failed", exc_info=True)

    async def _plans(self) -> None:
        """Turn plans spotted in messages and overheard speech into cards with Set / Dismiss buttons."""
        if not (CONFIG.get("plans", {}) or {}).get("enabled", True):
            return
        from . import plans
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, plans.scan_whatsapp)
        await plans.triage()

    async def _chief_check(self) -> None:
        """A few times a day, act like a chief of staff: look over everything open and do the safe next step unprompted."""
        times = self.cfg.get("chief_check")
        if not times:
            return
        now = datetime.now()
        for at in ([times] if isinstance(times, str) else times):
            hh, mm = (int(x) for x in str(at).split(":"))
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            slot = f"{now:%Y-%m-%d} {at}"
            if getattr(self, "_last_chief", "") != slot and target <= now <= target + timedelta(minutes=20):
                break
        else:
            return
        self._last_chief = slot
        if self.core.brain.busy:
            return                                  # never talk over a conversation
        log.info("running chief-of-staff check")
        from . import presence
        speak = presence.should_speak()
        prompt = ("[PROACTIVE] Chief-of-staff check. Take initiative: look over what is open for me and move it forward "
                  "without being asked. Check list_deadlines (overdue and due within three days), "
                  "emails I am waiting on replies to, recent WhatsApp messages in "
                  "data/whatsapp_inbox.jsonl, unread mail worth acting on, today's calendar and anything I said I would "
                  "do. Also: (1) list the mail across Gmail, iCloud and Outlook that needs a reply, and stage a draft for at "
                  "most three of the most important (drafts only, never sent); (2) turn any booking, train, flight, "
                  "parcel or event confirmation email into a calendar event if it is not already there; (3) for coursework "
                  "or exams due within a week, add up to two study blocks of 60 to 90 minutes to free calendar slots "
                  "(never over a class or an existing event, and not if blocks for that item already exist); "
                  "(4) recall anything personal I mentioned that has now happened (a test, an interview, a trip, a "
                  "hard conversation) that you have not asked me about yet: if nothing urgent needs me, ask how it "
                  "went instead, at most one such question a day; (5) if quiz_status shows cards due and you "
                  "have not mentioned it today, offer a five-minute quiz once. "
                  "For each thing that needs me, do the safe next step yourself: set a reminder, add a calendar "
                  "event, stage a draft for me to send, file a note, update the planner or Obsidian. Never send, "
                  "delete, spend money, publish or start the agent team on your own. Do not repeat anything you "
                  "already raised today, and leave alone what I have dismissed or said is done. Then say ONE short "
                  "sentence naming the most important thing and what you have already done about it; if nothing "
                  "needs me, say and do nothing. " +
                  ("Speak it naturally and briefly." if speak else
                   "I'm away from the laptop -- push it with notify_phone if it matters."))
        await self.core.handle_utterance(prompt, source="scheduler", speak=speak)

    async def _minerva_check(self) -> None:
        """A standalone weekday check for new Minerva/module activity, separate from the morning brief."""
        times = self.cfg.get("minerva_check")
        if not times:
            return
        now = datetime.now()
        if now.weekday() == 5:      # Saturday off
            return
        # The latest slot that has come round today, run late if it was missed. The laptop drops into
        # standby (lid shut, screen off) and wakes hours later: a 20-minute window meant the 9:00 sweep
        # was simply lost. A slot already run, or overtaken by the next one, is not run again.
        due = None
        for at in sorted([times] if isinstance(times, str) else times):   # one time, or a list of times a day
            hh, mm = (int(x) for x in str(at).split(":"))
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now:
                due = (at, target)
        if not due:
            return
        at, target = due
        slot = f"{now:%Y-%m-%d} {at}"
        if self._last_minerva_date == slot or self.core.brain.busy:
            return
        if now - target > timedelta(minutes=20):
            log.info("catching up the %s minerva check missed while the laptop was asleep", at)
        self._last_minerva_date = slot
        try:
            (DATA / "minerva_last.txt").write_text(slot, encoding="utf-8")
        except OSError:
            pass
        log.info("running minerva check")
        from . import presence
        speak = presence.should_speak()
        prompt = ("[PROACTIVE] Check my university email inbox first, then the course portal if needed, for anything new on "
                  "my modules since the last check (this runs several times a day; the laptop is unattended, so "
                  "you may open browser tabs and drive it freely) -- announcements, uploaded material, changed deadlines. For any "
                  "new material referenced (slides, handouts, lab sheets, readings, etc.), download it and save "
                  "it into that module's folder on the Desktop (a folder named after the module code, "
                  "created if missing) so those folders stay permanently up to "
                  "date -- don't just describe the material, actually fetch and file it. Then read each new file "
                  "and use add_note to jot a short summary of what it actually covers under that module, so that "
                  "if he later asks what something is about you can answer from that note instead of re-reading "
                  "the file. Never save a duplicate: before filing anything, check whether an identical file (same name or "
                  "same content) already exists in any module folder, and if it does skip it -- one copy only, even "
                  "when the portal shows the same file under several modules. "
                  "When the check is finished, close every browser tab and window you opened (leave his own alone). "
                  "Only speak up if there's something worth knowing; do and say nothing if there isn't. " +
                  ("Speak it naturally and briefly." if speak else
                   "I'm away from the laptop -- if there's something worth knowing, push it with notify_phone."))
        await self.core.handle_utterance(prompt, source="scheduler", speak=speak)
        await self._mac_sync()
