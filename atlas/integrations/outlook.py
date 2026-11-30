"""Work/school Microsoft 365 mail and calendar through the classic Outlook desktop app (COM).

No admin consent needed: whatever accounts are signed into Outlook are available.
Every public function runs COM on its own STA-initialised thread.
"""
from __future__ import annotations
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any

log = logging.getLogger("atlas.outlook")

OL_MAIL = 6
OL_CAL = 9
OL_APPT = 1
OL_MAILITEM = 0


_LOCK = threading.Lock()   # Outlook serves one caller at a time; overlapping calls get rejected

# When Outlook's COM server stops answering, Dispatch() does not raise: it blocks forever. Without
# these, every call after that waited two minutes for nothing and left another thread stuck behind
# it -- hundreds of failures a day, and no way for the rest of Atlas to know it was down.
LAUNCH_WAIT = 25            # seconds Outlook gets to answer at all before it is treated as hung
WORK_WAIT = 120             # then how long the actual request may take
_READY = threading.Event()  # set the moment Dispatch has answered (calls are serialised, so one will do)
_STUCK: threading.Thread | None = None   # the call that never came back, if any


_last_reap = 0.0
_keeper: threading.Thread | None = None


def _keep_open() -> None:
    """Hold one reference to Outlook for the life of this process.

    Outlook started for automation quits the moment its last reference is released, and every call
    here releases its own, so each one cold-started Outlook, add-ins and all: 1,200-1,700 launches a
    day, which made every mail and calendar read slow and kept leaving a half-started one hung. One
    standing reference keeps a single instance up. If it goes (a crash, or a reaped hang), the
    check raises and the next round attaches to whichever instance the next call starts.
    """
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    app = None
    while True:
        try:
            if app is None:
                app = win32com.client.Dispatch("Outlook.Application")
            app.Version                                # still there?
        except Exception:
            app = None
        time.sleep(60)


def _ensure_keeper() -> None:
    global _keeper
    if _keeper is None or not _keeper.is_alive():
        _keeper = threading.Thread(target=_keep_open, daemon=True, name="outlook-keeper")
        _keeper.start()


def _is_headless_server(name: str, cmdline: list[str], has_window: bool) -> bool:
    """Outlook started by COM for automation (-Embedding) and showing nothing.

    That is the only kind of Outlook this will ever end. One he opened himself has a window and no
    -Embedding flag, and is never touched.
    """
    return name.lower() == "outlook.exe" and any(a.lower() == "-embedding" for a in cmdline) and not has_window


def _reap_hung_server() -> int:
    """End a hung, windowless automation instance so the next call can launch a working one.

    Found the hard way: such an instance, launched by COM, stopped serving it and sat there for a
    day. Every later launch then failed with 0xc0000142 behind a modal dialog, and the only cure was
    someone ending the stuck process. It has no window and holds nothing that is not already in the
    mailbox, so this is done automatically, but at most once every ten minutes.
    """
    global _last_reap
    if time.time() - _last_reap < 600:
        return 0
    _last_reap = time.time()
    try:
        import psutil
        import win32gui
        import win32process
    except Exception:
        return 0
    windowed: set[int] = set()
    def _note(h, _):
        if win32gui.IsWindowVisible(h):
            windowed.add(win32process.GetWindowThreadProcessId(h)[1])
        return True
    try:
        win32gui.EnumWindows(_note, None)
    except Exception:
        return 0
    ended = 0
    for pr in psutil.process_iter(["name", "cmdline", "pid"]):
        try:
            if _is_headless_server(pr.info["name"] or "", pr.info["cmdline"] or [], pr.info["pid"] in windowed):
                log.warning("ending a hung, windowless Outlook automation server (pid %s)", pr.info["pid"])
                pr.kill()
                ended += 1
        except Exception:
            log.debug("could not end an Outlook process", exc_info=True)
    return ended


def _run(fn, *a, **kw):
    """Run fn in a fresh STA thread with COM initialised (Outlook COM dislikes async loops).

    Calls are serialised: Outlook's COM server is single-threaded, so a second request arriving while
    one is in flight (mail and calendar are often read in parallel) is refused with "call rejected".
    """
    global _STUCK
    box: dict[str, Any] = {}

    def target():
        import pythoncom
        pythoncom.CoInitialize()
        try:
            box["r"] = fn(*a, **kw)
        except Exception as e:
            box["e"] = e
        finally:
            pythoncom.CoUninitialize()
    # A thread from an earlier call is still inside Outlook: it is hung, and starting another would
    # only add a second thread to the pile. Say so at once, and recover on its own if it ever returns.
    if _STUCK is not None:
        if _STUCK.is_alive():
            raise RuntimeError("Outlook timed out earlier and is still not responding; it needs restarting")
        _STUCK = None
    t = threading.Thread(target=target, daemon=True)
    with _LOCK:
        _READY.clear()
        t.start()
        # Wait for Outlook to answer, or for the call to end on its own: a quick error from Dispatch
        # finishes the thread without ever setting _READY, and that is not a hang.
        deadline = time.time() + LAUNCH_WAIT
        while not _READY.is_set() and t.is_alive() and time.time() < deadline:
            _READY.wait(0.1)
        if not _READY.is_set() and t.is_alive():
            _STUCK = t
            ended = _reap_hung_server()
            raise TimeoutError(f"Outlook timed out: no answer from its COM server in {LAUNCH_WAIT}s"
                               + ("; I ended its hung background process, so the next try starts a fresh one" if ended
                                  else " (hung, or stuck on a dialog)"))
        t.join(WORK_WAIT)
        if t.is_alive():
            _STUCK = t
            raise TimeoutError(f"Outlook timed out: that request was still running after {WORK_WAIT}s")
    if _READY.is_set():
        _ensure_keeper()                               # Outlook is up now: keep it up
    if "e" in box:
        raise box["e"]
    return box.get("r")


def _app_ns(tries: int = 4):
    """The Outlook application and its MAPI namespace, retrying while Outlook is busy.

    A busy Outlook (still launching, or sitting on a modal dialog) refuses the call, and pywin32
    reports that as a bare AttributeError on the first method touched, so retry before giving up.
    """
    import win32com.client
    last: Exception | None = None
    for i in range(tries):
        try:
            app = win32com.client.Dispatch("Outlook.Application")
            _READY.set()                              # it answered: _run can stop treating it as hung
            return app, app.GetNamespace("MAPI")
        except Exception as e:
            last = e
            log.debug("Outlook not answering (attempt %d): %s", i + 1, e)
            time.sleep(0.5 * (i + 1))
    raise RuntimeError(f"Outlook is not answering ({last}); the classic Outlook desktop app may be busy or closed")


def _app():
    return _app_ns()[0]


def _ns():
    return _app_ns()[1]


def _stores(ns, account: str | None):
    out = []
    for i in range(1, ns.Stores.Count + 1):
        st = ns.Stores.Item(i)
        name = st.DisplayName
        if account and account.lower() not in name.lower():
            continue
        out.append(st)
    return out


def _accounts():
    ns = _ns()
    out = []
    for i in range(1, ns.Accounts.Count + 1):
        a = ns.Accounts.Item(i)
        out.append({"address": a.SmtpAddress, "name": a.DisplayName})
    return out


def accounts() -> list[dict]:
    return _run(_accounts)


_DATE_FMT: str | None = None


def _odate(dt: datetime) -> str:
    """A date/time written the way Outlook's Restrict() will read it.

    Restrict parses its date strings using the machine's REGIONAL short-date order, not a fixed
    one. The code wrote month/day/year, which on a UK machine reads 10/12/2026 as 10 December: a
    14-day mail search starting on 12 October matched nothing, silently, and was reported as an
    empty inbox. So the order is read from Windows rather than assumed.
    """
    global _DATE_FMT
    if _DATE_FMT is None:
        import ctypes
        pattern = "M/d/yyyy"                         # what Outlook expects when Windows cannot say
        try:
            buf = ctypes.create_unicode_buffer(80)
            if ctypes.windll.kernel32.GetLocaleInfoEx(None, 0x1F, buf, 80):    # LOCALE_SSHORTDATE
                pattern = buf.value
        except Exception:
            log.debug("could not read the regional date format", exc_info=True)
        fmt = re.sub(r"y{2,4}", "%Y", pattern)
        fmt = re.sub(r"M{1,2}", "%m", fmt)
        fmt = re.sub(r"d{1,2}", "%d", fmt)
        _DATE_FMT = fmt + " %H:%M"
    return dt.strftime(_DATE_FMT)


def _search_mail(query, account, days, limit, unread_only):
    ns = _ns()
    q = (query or "").lower()
    since = datetime.now() - timedelta(days=days)
    results = []
    failed: Exception | None = None
    searched = 0
    for st in _stores(ns, account):
        try:
            inbox = st.GetDefaultFolder(OL_MAIL)
            items = inbox.Items
            items.Sort("[ReceivedTime]", True)
        except Exception as e:
            failed = e                                     # e.g. one Exchange store offline: still search the others
            continue
        searched += 1
        # Newest first, so the date cut-off is done here and not with Restrict(): a date filter is
        # the thing that returned nothing on a UK-locale machine, and it can fail without an error.
        scanned = 0
        for it in items:
            scanned += 1
            if scanned > 400 or len(results) >= limit * 3:
                break
            try:
                if it.Class != 43:  # olMail
                    continue
                rt = it.ReceivedTime
                if datetime(rt.year, rt.month, rt.day, rt.hour, rt.minute) < since:
                    break                                  # everything after this is older still
                if unread_only and not it.UnRead:
                    continue
                subj, sender = it.Subject or "", (it.SenderName or "")
                addr = it.SenderEmailAddress or ""
                hay = f"{subj} {sender} {addr}".lower()
                if q and q not in hay and q not in (it.Body or "")[:2000].lower():
                    continue
                results.append({
                    "id": it.EntryID, "account": st.DisplayName, "subject": subj, "from": f"{sender} <{addr}>",
                    "received": it.ReceivedTime.strftime("%Y-%m-%d %H:%M"), "unread": bool(it.UnRead),
                    "preview": (it.Body or "")[:200].replace("\r\n", " ").strip(),
                })
            except Exception:
                continue
    if failed and not searched:
        raise failed                                       # nothing else to search: say why, not "no mail"
    results.sort(key=lambda r: r["received"], reverse=True)
    return results[:limit]


def search_mail(query: str = "", account: str | None = None, days: int = 7, limit: int = 15, unread_only: bool = False) -> list[dict]:
    return _run(_search_mail, query, account, days, limit, unread_only)


def _read_mail(entry_id):
    if not entry_id:
        raise ValueError("no message id given; pass the 'id' from outlook_search_mail")
    ns = _ns()
    try:
        it = ns.GetItemFromID(entry_id)
    except Exception:
        # Items in a non-default store (e.g. a second M365 account) can only be opened with that store's StoreID.
        it = None
        for st in _stores(ns, None):
            try:
                it = ns.GetItemFromID(entry_id, st.StoreID)
                break
            except Exception:
                continue
        if it is None:
            raise
    return {"subject": it.Subject, "from": f"{it.SenderName} <{it.SenderEmailAddress}>", "to": it.To, "cc": it.CC,
            "received": it.ReceivedTime.strftime("%Y-%m-%d %H:%M"), "body": (it.Body or "")[:8000],
            "attachments": [it.Attachments.Item(i).FileName for i in range(1, it.Attachments.Count + 1)]}


def read_mail(entry_id: str) -> dict:
    return _run(_read_mail, entry_id)


def _item(entry_id):
    ns = _ns()
    try:
        return ns.GetItemFromID(entry_id)
    except Exception:
        for st in _stores(ns, None):
            try:
                return ns.GetItemFromID(entry_id, st.StoreID)
            except Exception:
                continue
        raise


def _mark_read(entry_id):
    it = _item(entry_id)
    it.UnRead = False
    it.Save()
    return "marked read"


def mark_read(entry_id: str) -> str:
    return _run(_mark_read, entry_id)


def _send_mail(account, to, subject, body, cc):
    app, ns = _app_ns()
    mail = app.CreateItem(OL_MAILITEM)
    if account:
        for i in range(1, ns.Accounts.Count + 1):
            a = ns.Accounts.Item(i)
            if account.lower() in (a.SmtpAddress or "").lower() or account.lower() in (a.DisplayName or "").lower():
                mail.SendUsingAccount = a
                break
    mail.To, mail.Subject, mail.Body = to, subject, body
    if cc:
        mail.CC = cc
    mail.Send()
    return f"sent '{subject}' to {to}"


def send_mail(to: str, subject: str, body: str, account: str | None = None, cc: str | None = None) -> str:
    return _run(_send_mail, account, to, subject, body, cc)


def _events(start, end, account):
    ns = _ns()
    out = []
    for st in _stores(ns, account):
        try:
            cal = st.GetDefaultFolder(OL_CAL)
        except Exception:
            continue
        items = cal.Items
        items.Sort("[Start]")
        items.IncludeRecurrences = True
        flt = f"[Start] >= '{_odate(start)}' AND [End] <= '{_odate(end)}'"
        try:
            items = items.Restrict(flt)
        except Exception:
            continue
        n = 0
        for it in items:
            n += 1
            if n > 200:
                break
            try:
                out.append({"source": f"outlook:{st.DisplayName}", "title": it.Subject, "start": it.Start.strftime("%Y-%m-%dT%H:%M"),
                            "end": it.End.strftime("%Y-%m-%dT%H:%M"), "location": it.Location or "", "all_day": bool(it.AllDayEvent),
                            "organizer": getattr(it, "Organizer", ""), "attendees": (it.RequiredAttendees or "")[:300],
                            "body": (it.Body or "")[:500].strip()})
            except Exception:
                continue
    out.sort(key=lambda e: e["start"])
    return out


def events(start: datetime, end: datetime, account: str | None = None) -> list[dict]:
    return _run(_events, start, end, account)


def _calendar_names():
    ns = _ns()
    return [st.DisplayName for st in _stores(ns, None)]


def calendar_names() -> list[str]:
    """Outlook labels each calendar by its store name (matches the 'outlook:<name>' event source)."""
    return _run(_calendar_names)


def _create_event(subject, start, end, location, body, account):
    app, ns = _app_ns()
    stores = _stores(ns, account)
    if account and stores:
        appt = stores[0].GetDefaultFolder(OL_CAL).Items.Add(OL_APPT)
    else:
        appt = app.CreateItem(OL_APPT)
    appt.Subject, appt.Start, appt.End = subject, start, end
    if location:
        appt.Location = location
    if body:
        appt.Body = body
    appt.Save()
    return f"created '{subject}' {start:%Y-%m-%d %H:%M}"


def create_event(subject: str, start: datetime, end: datetime, location: str = "", body: str = "", account: str | None = None) -> str:
    return _run(_create_event, subject, start, end, location, body, account)
