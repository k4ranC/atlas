"""Gmail + Google Calendar. One OAuth consent covers both.

Setup: put the OAuth "Desktop app" client JSON at data/google_credentials.json, then run
    uv run python -m atlas.integrations.google
to sign in once. The token is stored at data/google_token.json.
"""
from __future__ import annotations
import base64
import logging
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path

from ..config import DATA, CONFIG, local_timezone

log = logging.getLogger("atlas.google")
SCOPES = ["https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/calendar"]
CRED = DATA / "google_credentials.json"
TOKEN = DATA / "google_token.json"
_creds = None


def is_configured() -> bool:
    return TOKEN.exists()


def creds(interactive: bool = False):
    global _creds
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    if _creds and _creds.valid:
        return _creds
    c = Credentials.from_authorized_user_file(str(TOKEN), SCOPES) if TOKEN.exists() else None
    if c and c.expired and c.refresh_token:
        try:
            c.refresh(Request())
        except Exception as e:
            # A revoked or expired refresh token is not fatal: drop it and sign in again
            # if we are allowed to, rather than dying before reaching the consent flow.
            log.warning("google refresh failed, re-authorising: %s", e)
            c = None
    if not c or not c.valid:
        if not interactive:
            raise RuntimeError("Google not signed in. Run: uv run python -m atlas.integrations.google")
        from google_auth_oauthlib.flow import InstalledAppFlow
        if not CRED.exists():
            raise RuntimeError(f"Missing {CRED}. Create an OAuth Desktop client in Google Cloud Console and download it there.")
        flow = InstalledAppFlow.from_client_secrets_file(str(CRED), SCOPES)
        c = flow.run_local_server(port=0, prompt="consent")
    TOKEN.write_text(c.to_json(), encoding="utf-8")
    _creds = c
    return c


def _gmail():
    from googleapiclient.discovery import build
    return build("gmail", "v1", credentials=creds(), cache_discovery=False)


def _cal():
    from googleapiclient.discovery import build
    return build("calendar", "v3", credentials=creds(), cache_discovery=False)


def _hdr(msg, name):
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def gmail_search(query: str = "in:inbox", limit: int = 15) -> list[dict]:
    svc = _gmail()
    res = svc.users().messages().list(userId="me", q=query, maxResults=limit).execute()
    out = []
    for m in res.get("messages", []):
        full = svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                          metadataHeaders=["From", "Subject", "Date"]).execute()
        out.append({"message_id": m["id"], "from": _hdr(full, "From"), "subject": _hdr(full, "Subject"), "date": _hdr(full, "Date"),
                    "snippet": full.get("snippet", ""), "unread": "UNREAD" in full.get("labelIds", [])})
    return out


def _body(payload) -> str:
    if payload.get("mimeType", "").startswith("text/plain") and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
    for p in payload.get("parts", []) or []:
        b = _body(p)
        if b:
            return b
    if payload.get("mimeType", "").startswith("text/html") and payload.get("body", {}).get("data"):
        import re
        html = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
        return re.sub(r"<[^>]+>", " ", html)
    return ""


def gmail_read(message_id: str) -> dict:
    svc = _gmail()
    m = svc.users().messages().get(userId="me", id=message_id, format="full").execute()
    return {"from": _hdr(m, "From"), "to": _hdr(m, "To"), "subject": _hdr(m, "Subject"), "date": _hdr(m, "Date"),
            "body": _body(m.get("payload", {}))[:8000].strip()}


def gmail_send(to: str, subject: str, body: str, cc: str | None = None) -> str:
    svc = _gmail()
    msg = MIMEText(body)
    msg["to"], msg["subject"] = to, subject
    if cc:
        msg["cc"] = cc
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    svc.users().messages().send(userId="me", body={"raw": raw}).execute()
    return f"sent '{subject}' to {to}"


def gmail_archive(message_id: str) -> str:
    """Out of the inbox and marked read; still in All Mail, so nothing is lost."""
    _gmail().users().messages().modify(userId="me", id=message_id, body={"removeLabelIds": ["UNREAD", "INBOX"]}).execute()
    return "archived"


def gmail_mark_read(message_id: str) -> str:
    _gmail().users().messages().modify(userId="me", id=message_id, body={"removeLabelIds": ["UNREAD"]}).execute()
    return "marked read"


def calendar_names() -> list[str]:
    svc = _cal()
    return [c.get("summary", "") for c in svc.calendarList().list().execute().get("items", []) if c.get("summary")]


def _correct_source_tz(wall_clock: str, wrong_tz: str, right_tz: str) -> str:
    """Some subscribed feeds (e.g. a university timetable) bake in the wrong timezone at
    subscribe time: Google renders the clock digits we asked for (right_tz), but the digits
    themselves are actually wrong_tz's local time, not right_tz's. Reinterpret and re-express."""
    from zoneinfo import ZoneInfo
    naive = datetime.strptime(wall_clock, "%Y-%m-%dT%H:%M")
    actual = naive.replace(tzinfo=ZoneInfo(wrong_tz))
    return actual.astimezone(ZoneInfo(right_tz)).strftime("%Y-%m-%dT%H:%M")


def events(start: datetime, end: datetime) -> list[dict]:
    svc = _cal()
    tz = local_timezone()
    fixes = CONFIG.get("calendars", {}).get("source_timezone_fixes", {}) or {}
    out = []
    cals = svc.calendarList().list().execute().get("items", [])
    for cal in cals:
        if cal.get("selected") is False:
            continue
        name = cal.get("summary") or ""
        wrong_tz = next((v for k, v in fixes.items() if k.lower() in name.lower()), None)
        res = svc.events().list(calendarId=cal["id"], timeMin=_iso(start), timeMax=_iso(end), singleEvents=True,
                                orderBy="startTime", timeZone=tz, maxResults=50).execute()
        for e in res.get("items", []):
            s = e.get("start", {}); en = e.get("end", {})
            st, fin = (s.get("dateTime") or s.get("date", ""))[:16], (en.get("dateTime") or en.get("date", ""))[:16]
            if wrong_tz and "date" not in s:
                try:
                    st, fin = _correct_source_tz(st, wrong_tz, tz), _correct_source_tz(fin, wrong_tz, tz)
                except Exception:
                    log.debug("could not correct source timezone for %s", name, exc_info=True)
            out.append({"source": f"google:{name}", "title": e.get("summary", "(no title)"),
                        "start": st, "end": fin,
                        "location": e.get("location", ""), "all_day": "date" in s, "attendees": ", ".join(a.get("email", "") for a in e.get("attendees", [])[:8]),
                        "body": (e.get("description") or "")[:500], "link": e.get("hangoutLink", "")})
    out.sort(key=lambda x: x["start"])
    return out


def _calendar_id(name: str) -> str:
    if not name:
        return "primary"
    cals = _cal().calendarList().list().execute().get("items", [])
    match = next((c for c in cals if name.lower() in (c.get("summary") or "").lower()), None)
    if not match:
        raise ValueError(f"no Google calendar matching '{name}'")
    return match["id"]


def create_event(title: str, start: datetime, end: datetime, location: str = "", description: str = "",
                 calendar: str = "") -> str:
    tz = local_timezone()
    body = {"summary": title, "location": location, "description": description,
            "start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz},
            "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}}
    e = _cal().events().insert(calendarId=_calendar_id(calendar), body=body).execute()
    return f"created '{title}' {start:%Y-%m-%d %H:%M} ({e.get('htmlLink', '')})"


def delete_event(title: str, day: datetime, calendar: str = "") -> dict:
    """Delete events on `day` whose title contains `title`.

    Returns {"removed": [...], "problems": [...]}: a calendar we could not read is reported rather
    than silently passed over, so "nothing matched" never stands in for "the lookup failed"."""
    svc = _cal()
    tz = local_timezone()
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    removed, problems = [], []
    for cal in svc.calendarList().list().execute().get("items", []):
        name = cal.get("summary") or ""
        if calendar and calendar.lower() not in name.lower():
            continue
        try:
            res = svc.events().list(calendarId=cal["id"], timeMin=_iso(start), timeMax=_iso(end),
                                    singleEvents=True, timeZone=tz, maxResults=50).execute()
        except Exception as e:
            log.warning("Google %s list failed: %s", name, e)
            problems.append(f"could not search Google {name}: {e}")
            continue
        for ev in res.get("items", []):
            if title.lower() not in (ev.get("summary") or "").lower():
                continue
            try:
                svc.events().delete(calendarId=cal["id"], eventId=ev["id"]).execute()
                removed.append(f"{ev.get('summary')} (Google {name})")
            except Exception as e:
                log.warning("Google delete failed for %s: %s", ev.get("summary"), e)
                problems.append(f"could not delete '{ev.get('summary')}' from Google {name}: {e}")
    return {"removed": removed, "problems": problems}


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        from zoneinfo import ZoneInfo
        dt = dt.replace(tzinfo=ZoneInfo(local_timezone()))
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


if __name__ == "__main__":
    c = creds(interactive=True)
    print("Google signed in. Token saved to", TOKEN)
    print("Inbox check:", [m["subject"] for m in gmail_search("in:inbox", 3)])
