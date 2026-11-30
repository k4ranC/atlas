"""iCloud calendar, reminders and mail using an app-specific password.

data/secrets.yaml:
    icloud:
      apple_id: you@icloud.com
      app_password: xxxx-xxxx-xxxx-xxxx     # from account.apple.com -> Sign-In and Security -> App-Specific Passwords
"""
from __future__ import annotations
import email
import email.utils
import imaplib
import logging
import smtplib
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

from ..config import load_secrets, CONFIG, local_timezone

log = logging.getLogger("atlas.icloud")
CALDAV_URL = "https://caldav.icloud.com/"


def _auth() -> tuple[str, str]:
    s = load_secrets().get("icloud", {})
    if not s.get("apple_id") or not s.get("app_password"):
        raise RuntimeError("iCloud not configured: add icloud.apple_id and icloud.app_password to data/secrets.yaml")
    return s["apple_id"], s["app_password"].replace("-", "")


def is_configured() -> bool:
    try:
        _auth()
        return True
    except RuntimeError:
        return False


def check() -> tuple[bool, str]:
    """Actually sign in to iCloud, rather than just confirm the file has fields in it.

    Setup calls this so a mistyped app-specific password is caught while the user is still
    sitting there, instead of surfacing days later as a tool that quietly never works.
    """
    if not is_configured():
        return False, "no Apple ID or app-specific password saved"
    try:
        calendars()
        return True, "signed in"
    except Exception as e:
        msg = str(e).splitlines()[0][:150] if str(e).strip() else type(e).__name__
        return False, msg


def _client():
    import caldav
    user, pw = _auth()
    return caldav.DAVClient(url=CALDAV_URL, username=user, password=pw)


def _tz():
    return ZoneInfo(local_timezone())


def calendars() -> list[str]:
    return [c.name for c in _client().principal().calendars()]


def events(start: datetime, end: datetime) -> list[dict]:
    out = []
    tz = _tz()
    if start.tzinfo is None:
        start, end = start.replace(tzinfo=tz), end.replace(tzinfo=tz)
    for cal in _client().principal().calendars():
        try:
            found = cal.search(start=start, end=end, event=True, expand=True)
        except Exception as e:
            log.debug("calendar %s search failed: %s", cal.name, e)
            continue
        for ev in found:
            try:
                for comp in ev.icalendar_instance.walk("VEVENT"):
                    ds, de = comp.get("dtstart").dt, (comp.get("dtend").dt if comp.get("dtend") else None)
                    all_day = not isinstance(ds, datetime)
                    if isinstance(ds, datetime):
                        ds = ds.astimezone(tz) if ds.tzinfo else ds
                    if isinstance(de, datetime):
                        de = de.astimezone(tz) if de.tzinfo else de
                    out.append({"source": f"icloud:{cal.name}", "title": str(comp.get("summary", "(no title)")),
                                "start": ds.strftime("%Y-%m-%dT%H:%M") if not all_day else ds.strftime("%Y-%m-%d"),
                                "end": (de.strftime("%Y-%m-%dT%H:%M") if isinstance(de, datetime) else (de.strftime("%Y-%m-%d") if de else "")),
                                "location": str(comp.get("location", "") or ""), "all_day": all_day,
                                "body": str(comp.get("description", "") or "")[:500]})
            except Exception as e:
                log.debug("event parse failed: %s", e)
    out.sort(key=lambda x: x["start"])
    return out


def create_event(title: str, start: datetime, end: datetime, calendar: str | None = None, location: str = "", description: str = "") -> str:
    cals = _client().principal().calendars()
    cal = next((c for c in cals if calendar and c.name.lower() == calendar.lower()), None) or cals[0]
    tz = _tz()
    cal.save_event(dtstart=start.replace(tzinfo=tz), dtend=end.replace(tzinfo=tz), summary=title, location=location, description=description)
    return f"created '{title}' in iCloud calendar {cal.name}"


def delete_event(title: str, day: datetime, calendar: str | None = None) -> dict:
    """Delete events on `day` whose summary contains `title`.

    Returns {"removed": [...], "problems": [...]}. iCloud rate-limits and drops connections often,
    so a calendar we could not search is reported, never silently treated as holding no match."""
    tz = _tz()
    start = day.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=tz)
    end = start + timedelta(days=1)
    removed, problems = [], []
    for cal in _client().principal().calendars():
        if calendar and calendar.lower() not in cal.name.lower():
            continue
        try:
            found = cal.search(start=start, end=end, event=True)
        except Exception as e:
            log.warning("iCloud %s search failed: %s", cal.name, e)
            problems.append(f"could not search iCloud {cal.name}: {e}")
            continue
        for ev in found:
            summary = next((str(c.get("summary", "")) for c in ev.icalendar_instance.walk("VEVENT")), "")
            if title.lower() not in summary.lower():
                continue
            try:
                ev.delete()
                removed.append(f"{summary} (iCloud {cal.name})")
            except Exception as e:
                log.warning("iCloud delete failed for %s: %s", summary, e)
                problems.append(f"could not delete '{summary}' from iCloud {cal.name}: {e}")
    return {"removed": removed, "problems": problems}


def reminders(include_completed: bool = False) -> list[dict]:
    out = []
    for cal in _client().principal().calendars():
        try:
            todos = cal.todos(include_completed=include_completed)
        except Exception:
            continue
        for t in todos:
            for comp in t.icalendar_instance.walk("VTODO"):
                due = comp.get("due")
                out.append({"list": cal.name, "title": str(comp.get("summary", "")), "due": due.dt.isoformat() if due else None,
                            "done": str(comp.get("status", "")).upper() == "COMPLETED", "uid": str(comp.get("uid", ""))})
    return out


def add_reminder(title: str, due: datetime | None = None, list_name: str | None = None) -> str:
    cals = [c for c in _client().principal().calendars()]
    todo_cals = []
    for c in cals:
        try:
            if "VTODO" in (c.get_supported_components() or []):
                todo_cals.append(c)
        except Exception:
            pass
    cal = next((c for c in todo_cals if list_name and c.name.lower() == list_name.lower()), None) or (todo_cals[0] if todo_cals else cals[0])
    kw = {"summary": title}
    if due:
        kw["due"] = due.replace(tzinfo=_tz())
    cal.save_todo(**kw)
    return f"added reminder '{title}' to {cal.name}"


def mail_search(query: str = "", limit: int = 15, unread_only: bool = False, days: int = 14) -> list[dict]:
    user, pw = _auth()
    out = []
    with imaplib.IMAP4_SSL("imap.mail.me.com") as M:
        M.login(user, pw)
        M.select("INBOX", readonly=True)
        since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        crit = ["SINCE", since]
        if unread_only:
            crit.append("UNSEEN")
        if query:
            crit += ["OR", "SUBJECT", f'"{query}"', "FROM", f'"{query}"']
        typ, data = M.search(None, *crit)
        if typ != "OK":
            raise RuntimeError(f"iCloud mail search rejected by the server: {typ} {data}")
        # a server with no matches may answer OK with no SEARCH line at all, i.e. data == [None]
        ids = (data[0] or b"").split()[-limit:]
        for i in reversed(ids):
            _, msg_data = M.fetch(i, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)] FLAGS)")
            raw = b"".join(p[1] for p in msg_data if isinstance(p, tuple))
            m = email.message_from_bytes(raw)
            out.append({"uid": i.decode(), "from": str(make_header(decode_header(m.get("From", "")))),
                        "subject": str(make_header(decode_header(m.get("Subject", "")))), "date": m.get("Date", ""),
                        "unread": b"\\Seen" not in (msg_data[0][0] if msg_data and isinstance(msg_data[0], tuple) else b"")})
    return out


def mail_read(uid: str) -> dict:
    user, pw = _auth()
    with imaplib.IMAP4_SSL("imap.mail.me.com") as M:
        M.login(user, pw)
        M.select("INBOX", readonly=True)
        _, msg_data = M.fetch(uid.encode(), "(BODY.PEEK[])")
        m = email.message_from_bytes(msg_data[0][1])
        body = ""
        for part in m.walk() if m.is_multipart() else [m]:
            if part.get_content_type() == "text/plain":
                body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                break
        return {"from": str(make_header(decode_header(m.get("From", "")))), "to": m.get("To", ""),
                "subject": str(make_header(decode_header(m.get("Subject", "")))), "date": m.get("Date", ""), "body": body[:8000]}


def mail_mark_read(uid: str) -> str:
    user, pw = _auth()
    with imaplib.IMAP4_SSL("imap.mail.me.com") as M:
        M.login(user, pw)
        M.select("INBOX")
        M.store(uid.encode(), "+FLAGS", "\\Seen")
    return "marked read"


def mail_send(to: str, subject: str, body: str) -> str:
    user, pw = _auth()
    msg = MIMEText(body)
    msg["From"], msg["To"], msg["Subject"] = user, to, subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    with smtplib.SMTP("smtp.mail.me.com", 587) as s:
        s.starttls()
        s.login(user, pw)
        s.send_message(msg)
    # SMTP does not file a copy, so without this nothing sent from here ever shows in Sent Messages.
    try:
        with imaplib.IMAP4_SSL("imap.mail.me.com") as M:
            M.login(user, pw)
            M.append('"Sent Messages"', "(\\Seen)", imaplib.Time2Internaldate(datetime.now().astimezone()), msg.as_bytes())
    except Exception:
        log.warning("sent to %s but could not file a copy in Sent Messages", to, exc_info=True)
    return f"sent '{subject}' to {to} from iCloud"
