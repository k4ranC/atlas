"""Web server: serves the HUD, streams events over a websocket, accepts phone audio and text,
and exposes a tiny internal API that the MCP tool server calls back into."""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .bus import BUS
from .config import ROOT, CONFIG
from .notify import notify_phone
from . import reminders as rem
from . import presence

log = logging.getLogger("atlas.server")
UI = ROOT / "ui"


def create_app(core) -> FastAPI:
    app = FastAPI(title="Atlas")
    clients: set[WebSocket] = set()

    async def broadcast(ev: dict) -> None:
        if not clients:
            return
        msg = json.dumps(ev, ensure_ascii=False)
        dead = []
        for ws in list(clients):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            clients.discard(ws)

    BUS.subscribe(broadcast)

    # Phones (Safari and the home-screen app especially) keep the page's files for days when nothing
    # says otherwise, so a UI change never arrived. no-cache makes them check for a newer copy each time.
    NO_CACHE = {"Cache-Control": "no-cache"}

    @app.get("/")
    async def index():
        return FileResponse(UI / "index.html", headers=NO_CACHE)

    @app.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(UI / "manifest.webmanifest", media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=str(UI)), name="static")
    for name in ("style.css", "app.js", "voice.js", "cards.js", "desk.js", "home.js", "icon.png"):
        app.add_api_route(f"/{name}", (lambda n: (lambda: FileResponse(UI / n, headers=NO_CACHE)))(name), methods=["GET"])

    # The desktop app's card, draft, activity and desk windows (desktop/ is the app; these pages are
    # served from here so both machines always show the laptop's current version).
    @app.get("/desktop/{name}")
    async def desktop_page(name: str):
        f = UI / "desktop" / name
        if f.parent != UI / "desktop" or not f.is_file():
            return PlainTextResponse("not found", status_code=404)
        return FileResponse(f, headers=NO_CACHE)

    # ------------------------------------------------------------ websocket (UI + phone)
    def _recent_turns(path, n: int = 8) -> list[dict]:
        """The last few exchanges from today and yesterday, so an opened page shows the conversation, not a blank.
        Scheduler turns are skipped: their prompts are long instructions, not something he said."""
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
        except OSError:
            return []
        # Today and yesterday: "today only" left the chat blank every morning until he said something.
        days = {datetime.now().strftime("%Y-%m-%d"), (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")}
        turns: list[dict] = []
        for ln in lines:
            if ln[:10] not in days:
                continue
            who, _, text = ln[20:].partition("] ")
            who = who.lstrip("[")
            if who == "user" and not text.startswith("[PROACTIVE]"):
                turns.append({"q": text, "a": ""})
            elif who == "atlas" and turns and not turns[-1]["a"]:
                turns[-1]["a"] = text
        return [t for t in turns if t["a"]][-n:]

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        clients.add(ws)
        remote = ws.client and ws.client.host not in ("127.0.0.1", "::1", "localhost")
        if remote:
            presence.phone_clients += 1
        snap = BUS.snapshot()
        snap["presence"] = presence.snapshot()
        snap["mic"] = {"listening": core.listening}
        snap["voice"] = {"muted": core.voice.output_muted}
        b = core.brain
        snap["model"] = {"model": b.current_model or (b.mode if b.mode in ("haiku", "sonnet", "opus", "fable") else None), "mode": b.mode,
                         "reason": f"{b.mode} mode" if b.mode != "auto" else "auto"}
        snap["recent"] = _recent_turns(b.history_path)
        await ws.send_text(json.dumps(snap, ensure_ascii=False))
        pcm_chunks: list[bytes] = []
        recording, wake_started, barge = False, False, False
        device, prefix = "", ""
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    if recording:
                        pcm_chunks.append(msg["bytes"])
                    continue
                data = json.loads(msg.get("text") or "{}")
                t = data.get("type")
                if t == "text":
                    # Every other open page (the phone, the Mac) sees the question too, instead of
                    # filing the reply as a background check it has no question for.
                    # `device` says which machine he typed on, so only that one's desktop app opens windows
                    BUS.emit({"type": "transcript", "text": data.get("text", ""), "device": str(data.get("device", ""))[:20]})
                    asyncio.create_task(core.handle_utterance(data.get("text", ""), source="text"))
                elif t == "audio_start":
                    if data.get("auto") and core.voice.speaking.is_set() and not data.get("prefix"):
                        # the page's wake listener fired while Atlas is talking: it is either my own voice
                        # coming back or him saying my name to shut me up. Keep talking, record it, and
                        # decide from the words at audio_end.
                        pcm_chunks, recording, wake_started, barge = [], True, False, True
                        continue
                    barge = False
                    # voice mode: the words he cut in with, already heard by the page, so they lead the transcript
                    prefix = str(data.get("prefix", ""))[:300]
                    pcm_chunks, recording, wake_started = [], True, bool(data.get("wake"))
                    device = str(data.get("device", ""))[:20]
                    core.voice.stop()
                    BUS.emit({"type": "state", "state": "listening"})
                elif t == "audio_end":
                    recording = False
                    raw = b"".join(pcm_chunks)
                    pcm_chunks = []
                    if len(raw) < 16000 and not prefix:  # under half a second
                        BUS.emit({"type": "state", "state": "idle"})
                        continue
                    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    BUS.emit({"type": "state", "state": "transcribing"})
                    text = await asyncio.get_running_loop().run_in_executor(None, core.transcriber.transcribe, audio) if len(raw) >= 16000 else ""
                    if prefix:
                        text, prefix = f"{prefix} {text or ''}".strip(), ""
                    log.info("phone heard: %r", text)
                    if barge:
                        barge = False
                        # just my name, or a plain "stop", means stop speaking
                        # Whisper adds commas and full stops ("Hey, Atlas."), so compare bare words.
                        said = " ".join(re.findall(r"[a-z']+", (text or "").lower()))
                        if core.voice.speaking.is_set() and said in {"atlas", "hey atlas", "jarvis", "hey jarvis", "stop", "atlas stop", "stop atlas", "quiet", "shut up", "be quiet", "enough"}:
                            log.info("heard %r while speaking: stopping", text)
                            core.voice.stop()
                            BUS.emit({"type": "toast", "text": "STOPPED"})
                        BUS.emit({"type": "state", "state": "idle" if not core.brain.busy else "working"})
                        continue
                    if text:
                        core.ears.last_wav = audio       # so a voice can be enrolled from this device's microphone too
                    if text and wake_started:
                        # started by the wake word, so check it was an enrolled voice and not a video saying it
                        from .integrations import speaker
                        who, score = await asyncio.get_running_loop().run_in_executor(None, speaker.identify, audio)
                        log.info("page wake voice: %s (best %.2f) for %r", who, score, text[:40])
                        if (CONFIG.get("speaker") or {}).get("gate_page") and speaker.rejects(who, score):
                            log.info("ignored %r from the page: voice matched nobody enrolled (best %.2f)", text, score)
                            BUS.emit({"type": "toast", "text": "VOICE NOT RECOGNISED"})
                            text = ""
                    if text:
                        BUS.emit({"type": "transcript", "text": text, "device": device})
                        asyncio.create_task(core.handle_utterance(text, source="phone", device=device or None))
                    else:
                        BUS.emit({"type": "state", "state": "idle"})
                elif t == "detach":
                    from . import attachments
                    attachments.drop(int(data.get("index", -1)))
                elif t == "client_log":
                    log.info("page: %s", str(data.get("text", ""))[:200])
                elif t == "mic":
                    core.set_listening(data.get("listening", True))
                elif t == "voice":
                    core.set_voice_muted(data.get("muted", True))
                elif t == "stop":
                    core.voice.stop()
                    BUS.emit({"type": "toast", "text": "INTERRUPTING…"})
                    asyncio.create_task(core.brain.hard_interrupt("interrupted"))
                    BUS.emit({"type": "state", "state": "idle"})
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("websocket error")
        finally:
            clients.discard(ws)
            if remote:
                presence.phone_clients = max(0, presence.phone_clients - 1)

    # ------------------------------------------------------------ internal API (called by the MCP tool server)
    @app.post("/api/internal/speak")
    async def api_speak(req: Request):
        d = await req.json()
        await core.voice.say(d.get("text", ""))
        return PlainTextResponse("speaking")

    @app.post("/api/internal/headline")
    async def api_headline(req: Request):
        d = await req.json()
        BUS.emit({"type": "headline", "text": d.get("text", ""), "sub": d.get("sub", "")})
        return PlainTextResponse("ok")

    @app.post("/api/internal/card")
    async def api_card(req: Request):
        d = await req.json()
        BUS.emit({"type": "card", **d})
        return PlainTextResponse("ok")

    @app.post("/api/internal/notify")
    async def api_notify(req: Request):
        d = await req.json()
        ok = await asyncio.get_running_loop().run_in_executor(None, notify_phone, d.get("text", ""), d.get("title", "Atlas"), d.get("priority", "default"))
        return PlainTextResponse("pushed" if ok else "push not configured (set phone.ntfy_topic in config.yaml)")

    @app.get("/api/status")
    async def status():
        return JSONResponse({"state": BUS.state, "session": core.brain.session_id, "busy": core.brain.busy, "name": (CONFIG.get("user") or {}).get("name", ""),
                             "whisper": core.transcriber.device, "listening": core.listening, "time": datetime.now().isoformat(),
                             "presence": presence.snapshot(), "reminders": rem.list_all()})

    @app.post("/api/desk/study")
    async def desk_study(req: Request):
        """Start or stop a study block from the dashboard's timer.

        Straight to the module rather than through the brain: pressing a button on a timer should
        start the timer, not cost a round trip to Claude and ten seconds of waiting.
        """
        d = await req.json()
        from . import study
        loop = asyncio.get_running_loop()
        if d.get("stop"):
            out = await loop.run_in_executor(None, study.stop)
            return JSONResponse({"ok": bool(out), "status": await loop.run_in_executor(None, study.status)})
        minutes = max(5, min(int(d.get("minutes") or 25), 180))
        module = str(d.get("module") or "")
        if not module:
            # Whatever he is most behind on: the module whose next deadline is soonest.
            try:
                from . import courses
                nxt = [c for c in courses.all_courses() if c.get("next")]
                nxt.sort(key=lambda c: c["next"].get("due", ""))
                module = (nxt[0]["short"] or nxt[0]["name"]) if nxt else "study"
            except Exception:
                module = "study"
        await loop.run_in_executor(None, study.start, module, minutes, 5, 1)
        return JSONResponse({"ok": True, "status": await loop.run_in_executor(None, study.status)})

    _inbox = {"at": 0.0, "rows": []}

    @app.get("/api/study/inbox")
    async def study_inbox():
        """Recent mail in the Leeds Outlook account, for the Study tab. Cached for five minutes."""
        import time
        if time.time() - _inbox["at"] < 300 and _inbox["rows"]:
            return JSONResponse({"rows": _inbox["rows"]})
        try:
            from .integrations import outlook
            rows = await asyncio.get_running_loop().run_in_executor(
                None, lambda: outlook.search_mail("", "leeds", 14, 12, False))
        except Exception:
            log.warning("study: leeds inbox unavailable", exc_info=True)
            return JSONResponse({"rows": _inbox["rows"], "error": True})
        _inbox.update(at=time.time(), rows=[{k: r[k] for k in ("subject", "from", "received", "unread", "preview")}
                                            for r in rows])
        return JSONResponse({"rows": _inbox["rows"]})

    @app.get("/api/team")
    async def team_list():
        from . import team
        return JSONResponse(team.list_all())

    @app.post("/api/team")
    @app.post("/api/internal/team_run")
    async def team_run(req: Request):
        """Put a team of agents on a goal: {"goal": "..."}. Progress shows on the desk's Team tab."""
        from . import team
        goal = str((await req.json()).get("goal", "")).strip()
        if not goal:
            return JSONResponse({"error": "give the team a goal"}, status_code=400)
        try:
            return JSONResponse(team.start(goal))
        except RuntimeError as e:
            return JSONResponse({"error": str(e)}, status_code=429)

    @app.post("/api/ventures")
    async def ventures_write(req: Request):
        """Publish, update or remove a venture from the Ventures tab."""
        from . import ventures
        d = await req.json()
        loop = asyncio.get_running_loop()
        act = d.get("do", "update")
        try:
            if act == "publish":
                v = await loop.run_in_executor(None, ventures.publish, d.get("id", ""))
            elif act == "update":
                v = ventures.update(d.get("id", ""), **{k: d.get(k) for k in ("status", "stage", "next_action", "metrics")})
            elif act == "remove":
                v = ventures.remove(d.get("id", ""))
            else:
                return JSONResponse({"ok": False, "error": "unknown action"}, status_code=400)
        except Exception as e:
            log.warning("ventures: %s failed: %s", act, e)
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": bool(v), "venture": v})

    @app.post("/api/planner")
    async def planner_write(req: Request):
        """Add, update or remove a grade, topic, goal, project, trip or idea from the desk's own forms.

        Straight to the store, like the study timer: typing a grade into a box should not need a
        round trip to the model.
        """
        from . import planner
        d = await req.json()
        act = d.get("do", "add")
        try:
            if act == "add":
                x = planner.add(d.get("kind", "idea"), d.get("title", ""), d.get("module", ""), d.get("value"),
                                d.get("weight") or 0, d.get("parent", ""), d.get("area", ""), d.get("date", ""),
                                d.get("note", ""))
            elif act == "update":
                x = planner.update(d.get("id", ""), **{k: d.get(k) for k in ("title", "value", "weight", "note", "done", "date")})
            elif act == "remove":
                x = planner.remove(d.get("id", ""))
            else:
                return JSONResponse({"ok": False, "error": "unknown action"}, status_code=400)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": bool(x), "item": x})

    @app.get("/api/desk")
    async def desk(request: Request):
        """Everything the dashboard draws, in one request.

        One endpoint rather than seven, because the desk is read on a timer and seven polls would
        mean seven calendar round-trips. It is all read-only and none of it is urgent, so it is
        gathered off the loop together.
        """
        fresh = request.query_params.get("fresh") == "1"      # a refresh button: skip the calendar cache
        out = await asyncio.get_running_loop().run_in_executor(None, _gather_desk, fresh)
        return JSONResponse(out)

    @app.get("/api/agenda")
    async def agenda():
        """What the Up Next tab shows: coursework deadlines, the next few days of events, reminders
        still to fire, habits not yet done today, and anything he meant to ask someone."""
        out = await asyncio.get_running_loop().run_in_executor(None, _gather_agenda)
        return JSONResponse(out)

    @app.get("/api/minerva-week")
    async def minerva_week():
        """The Mac desktop widget: the newest Minerva updates, and coursework and exams due by the end of this week."""
        out = await asyncio.get_running_loop().run_in_executor(None, _gather_minerva_week)
        return JSONResponse(out)

    @app.post("/api/internal/draft")
    async def api_draft(req: Request):
        """The tool server staging an outbound message for approval."""
        from . import outbox
        d = await req.json()
        draft = outbox.stage(d.get("kind", "email"), d.get("to", ""), d.get("body", ""),
                             d.get("subject", ""), d.get("account", ""), d.get("cc", ""))
        where = "WhatsApp message" if draft["kind"] == "whatsapp" else "email"
        return PlainTextResponse(
            f"The {where} to {draft['to']} is on screen waiting for him to read and send it. "
            f"It has NOT been sent. Tell him it is up, and do not read the body out.")

    # What a button on a card is allowed to do. An explicit table rather than anything that
    # resolves a name to a function: the page is reachable from the phone, so this is an edge,
    # and it should only ever be able to tick off the handful of things it draws buttons for.
    CARD_ACTIONS = {
        "habit_done": lambda arg: __import__("atlas.habits", fromlist=["x"]).mark_done(arg),
        "habit_later": lambda arg: __import__("atlas.habits", fromlist=["x"]).defer_until_home(arg),
        "follow_up_done": lambda arg: __import__("atlas.network", fromlist=["x"]).complete(arg)[0],
        "log_contact": lambda arg: __import__("atlas.network", fromlist=["x"]).log_contact(arg)[0],
        "deadline_done": lambda arg: bool(__import__("atlas.student", fromlist=["x"]).complete_deadline(arg)),
        "deadline_undone": lambda arg: bool(__import__("atlas.student", fromlist=["x"]).complete_deadline(arg, done=False)),
        "cancel_reminder": lambda arg: rem.cancel(arg),
        "plan_accept": lambda arg: __import__("atlas.plans", fromlist=["x"]).accept(arg),
        "plan_dismiss": lambda arg: __import__("atlas.plans", fromlist=["x"]).dismiss(arg),
    }

    @app.post("/api/triage")
    async def triage_apply(req: Request):
        """The Apply button on a triage card. File and ignore are done here, directly, because they are
        the two safe mail actions; a reply means a draft, so those go to the brain, which writes one
        card per message for him to send himself. Nothing is sent from here."""
        from .integrations import google, icloud, outlook
        d = await req.json()
        rows = [r for r in (d.get("choices") or []) if isinstance(r, dict)]
        done, failed, replies = 0, [], []
        for r in rows:
            act, acct, mid = str(r.get("action", "")), str(r.get("account", "")), str(r.get("id", ""))
            if act == "reply":
                replies.append(r)
                continue
            if act not in ("file", "ignore") or not mid:
                continue
            try:
                fn = (google.gmail_archive if act == "file" else google.gmail_mark_read) if acct == "gmail" \
                    else icloud.mail_mark_read if acct == "icloud" else outlook.mark_read
                await asyncio.get_running_loop().run_in_executor(None, fn, mid)
                done += 1
            except Exception as e:
                log.warning("triage %s failed for %s: %s", act, r.get("subject", mid), e)
                failed.append(str(r.get("subject") or mid)[:60])
        if replies:
            lines = "; ".join(f"{r.get('account')} id {r.get('id')}: {r.get('subject')} from {r.get('from')}" for r in replies)
            asyncio.create_task(core.handle_utterance(
                f"[TRIAGE] I ticked these for a reply; read each and stage one draft card per message for me to send myself, "
                f"never send: {lines}", source="text", speak=False))
        BUS.emit({"type": "card", "id": "triage", "remove": True})
        return JSONResponse({"ok": not failed, "done": done, "replies": len(replies), "failed": failed})

    @app.post("/api/card-action")
    async def card_action(req: Request):
        """A button on a card in the Intelligence panel."""
        d = await req.json()
        fn = CARD_ACTIONS.get(str(d.get("do", "")))
        if not fn:
            return JSONResponse({"ok": False, "error": "unknown action"}, status_code=400)
        try:
            ok = await asyncio.get_running_loop().run_in_executor(None, fn, str(d.get("arg", "")))
        except Exception as e:
            log.exception("card action failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
        log.info("card action %s(%r) -> %s", d.get("do"), d.get("arg"), ok)
        return JSONResponse({"ok": bool(ok)})

    @app.get("/api/outbox")
    async def outbox_list():
        from . import outbox
        return JSONResponse({"drafts": outbox.pending()})

    @app.post("/api/outbox/{draft_id}")
    async def outbox_act(draft_id: str, req: Request):
        """Send, save or discard a draft. Sending dispatches exactly the text posted here."""
        from . import outbox
        d = await req.json()
        action = str(d.get("action", "")).lower()
        if action == "discard":
            return JSONResponse({"ok": outbox.discard(draft_id)})
        if action == "save":
            return JSONResponse({"ok": outbox.update(draft_id, **d.get("fields", {}))})
        if action == "send":
            ok, msg = await asyncio.get_running_loop().run_in_executor(
                None, lambda: outbox.send(draft_id, **d.get("fields", {})))
            return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)
        return JSONResponse({"error": "action must be send, save or discard"}, status_code=400)

    @app.post("/api/status/refresh")
    async def status_refresh():
        """The refresh button on the system sheet: recompute connections, weather, habits and recent
        changes right now instead of waiting for the next tick, and push the result over the socket."""
        await core.scheduler.refresh_status()
        return JSONResponse({"ok": True})

    @app.post("/api/interrupt")
    async def api_interrupt():
        """Stop whatever Atlas is doing right now (kills a stuck tool call if needed)."""
        core.voice.stop()
        await core.brain.hard_interrupt("interrupted")
        return JSONResponse({"busy": core.brain.busy})

    @app.get("/api/mic")
    async def mic_get():
        return JSONResponse({"listening": core.listening})

    @app.post("/api/mic")
    async def mic_set(req: Request):
        """Master microphone switch. Off closes the input stream outright."""
        d = await req.json()
        return JSONResponse({"listening": core.set_listening(d.get("listening", True))})

    @app.get("/api/voice")
    async def voice_get():
        return JSONResponse({"muted": core.voice.output_muted})

    @app.post("/api/voice")
    async def voice_set(req: Request):
        """Mute/unmute Atlas speaking aloud (separate from the microphone)."""
        d = await req.json()
        return JSONResponse({"muted": core.set_voice_muted(d.get("muted", True))})

    @app.get("/api/voices")
    async def voices_list():
        from .integrations import speaker
        return JSONResponse({"available": speaker.available(), "enrolled": speaker.known()})

    @app.post("/api/internal/voice_mute")
    async def api_voice_mute(req: Request):
        d = await req.json()
        return PlainTextResponse("muted" if core.set_voice_muted(d.get("muted", True)) else "voice on")

    @app.post("/api/internal/enroll")
    async def api_enroll(req: Request):
        """Learn a voice from the most recent thing Atlas heard."""
        d = await req.json()
        wav = getattr(core.ears, "last_wav", None)
        if wav is None:
            return PlainTextResponse("No recent speech to learn from. Ask the person to say a full sentence, then enrol.")
        from .integrations import speaker
        ok, msg = await asyncio.get_running_loop().run_in_executor(None, speaker.enroll, d.get("name", "someone"), wav)
        return PlainTextResponse(msg)

    @app.get("/api/presence")
    async def presence_get():
        return JSONResponse(presence.snapshot())

    @app.post("/api/whatsapp_in")
    async def whatsapp_in(req: Request):
        """The WhatsApp bridge forwards each incoming message: {chat, name, text, ts}. Rules live in
        data/whatsapp_rules.json as [{"from": "sam", "text": "regex", "alarm": "what to ring"}] or
        {"from": "alex", "say": "said aloud, {name} filled in", "call": true for calls}."""
        import json, re
        from pathlib import Path
        d = await req.json()
        if d.get("mine"):                       # something he sent: only worth reading for plans, never announced or filed
            from . import plans
            plans.ingest(d.get("text", ""), "whatsapp", who="me (wrote this to " + (d.get("name") or "someone") + ")")
            return JSONResponse({"ok": True})
        data = Path(__file__).resolve().parent.parent / "data"
        with open(data / "whatsapp_inbox.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(d) + "\n")
        try:
            rules = json.loads((data / "whatsapp_rules.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rules = []
        for r in rules:
            if r["from"].lower() not in str(d.get("name", "")).lower() or d.get("call") != bool(r.get("call")):
                continue
            if not re.search(r.get("text", ""), str(d.get("text", "")), re.I):
                continue
            if r.get("alarm"):
                core.start_alarm(r["alarm"])
                break
            if d.get("group"):
                continue                # spoken announcements are for one-to-one chats; only alarms fire from groups
            await core.voice.say(r["say"].format(name=d.get("name", "")))
        return JSONResponse({"ok": True})

    @app.post("/api/location")
    async def location_post(req: Request):
        """The phone reports where it is: {"lat": .., "lon": ..}. Optionally {"name": "Grandma's"}
        to save that spot as a place in the same call (what the 'save this place' Shortcut does)."""
        d = await req.json()
        from . import places
        try:
            lat, lon = float(d["lat"]), float(d["lon"])
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"error": "send lat and lon"}, status_code=400)
        here = places.report_location(lat, lon, d.get("accuracy"))
        presence.refresh_if_changed()
        asyncio.create_task(guide(lat, lon))
        if d.get("name"):
            ok, msg = places.save_place(str(d["name"]), lat, lon, kind=d.get("kind", "home"))
            here["saved"] = msg
        return JSONResponse(here)

    async def guide(lat: float, lon: float) -> None:
        """If the user asked to be guided somewhere, check this fix against the route and say what is next."""
        from . import nav
        try:
            say, card = await asyncio.get_running_loop().run_in_executor(None, nav.on_location, lat, lon)
            if card:
                BUS.emit(card if card.get("type") else {"type": "card", "id": "navigation", **card})
            for line in say:
                await core.announce(line, push=True, title="Directions", urgent=False)
        except Exception:
            log.exception("guidance failed")

    @app.post("/api/internal/nav_start")
    async def api_nav_start(req: Request):
        d = await req.json()
        from . import nav
        try:
            out = await asyncio.get_running_loop().run_in_executor(None, nav.start, d.get("destination", ""), d.get("mode", "foot"))
        except Exception as e:
            log.warning("guidance could not start: %s", e)
            out = {"error": "unavailable", "note": "The routing service did not answer."}
        return JSONResponse(out)

    @app.post("/api/internal/nav_stop")
    async def api_nav_stop():
        from . import nav
        was = nav.stop()
        BUS.emit({"type": "card", "id": "navigation", "remove": True})
        return PlainTextResponse("stopped" if was else "no guidance was running")

    @app.get("/api/internal/nav_status")
    async def api_nav_status():
        from . import nav
        return JSONResponse(nav.status())

    @app.get("/api/location")
    async def location_get():
        from . import places
        return JSONResponse(places.where_am_i())

    @app.get("/api/places")
    async def places_get():
        from . import places
        return JSONResponse(places.list_places())

    # Media cards point at files on disk. Only the folders Atlas itself writes are reachable,
    # resolved and checked after following symlinks, so a card can never be used to read the
    # rest of the machine.
    MEDIA_ROOTS = [(ROOT / "data" / "attachments").resolve(),
                   (ROOT / "data" / "screenwatch").resolve(),
                   (ROOT / "data" / "phone").resolve()]

    @app.get("/api/file")
    async def api_file(p: str = ""):
        try:
            target = Path(p).resolve()
        except Exception:
            return JSONResponse({"error": "bad path"}, status_code=400)
        if not any(target.is_relative_to(root) for root in MEDIA_ROOTS):
            log.warning("refused to serve %s: outside the media folders", target)
            return JSONResponse({"error": "not allowed"}, status_code=403)
        if not target.is_file():
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(target)

    @app.post("/api/attach")
    async def api_attach(file: UploadFile = File(...)):
        """A photo, video or document handed over for context, from the file picker, a drag-drop or a paste.

        Staged rather than acted on: it is handed to the brain with whatever is said next, so
        "what's wrong with this?" and the picture arrive in the same turn.
        """
        from . import attachments
        ok, msg, path = await asyncio.get_running_loop().run_in_executor(
            None, attachments.stage, await file.read(), file.filename or "attachment")
        if not ok:
            return JSONResponse({"error": msg}, status_code=400)
        BUS.emit({"type": "toast", "text": "ATTACHED · " + Path(path).name.upper()[:30]})
        return JSONResponse({"path": path, "message": msg})

    @app.post("/api/phone-screen")
    async def phone_screen_post(req: Request):
        """The phone shares a screenshot: POST the image file itself as the request body."""
        from . import phonescreen
        ok, msg = phonescreen.save(await req.body())
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)

    @app.get("/api/calendars")
    async def calendars_list():
        from .integrations import calendars as cal
        rows = await asyncio.get_running_loop().run_in_executor(None, cal.list_all_calendars)
        return JSONResponse(rows)

    @app.post("/api/internal/quit")
    async def api_quit(req: Request):
        """Stop Atlas, as the tray's Quit does (the desktop app's tray, when it replaces that one).
        The laptop only: from anywhere else this would be a remote off-switch."""
        if not req.client or req.client.host not in ("127.0.0.1", "::1"):
            return PlainTextResponse("only from this machine", status_code=403)
        log.info("quit requested from the desktop app")
        asyncio.get_running_loop().call_later(0.3, os._exit, 0)   # exit 0: run.ps1 takes that as him quitting
        return PlainTextResponse("quitting")

    @app.post("/api/internal/restart")
    async def api_restart(req: Request):
        d = await req.json()
        core.request_restart(d.get("reason", "requested by Atlas"), d.get("continue_note", ""))
        return PlainTextResponse("restarting")

    @app.post("/api/presence")
    async def presence_set(req: Request):
        """iPhone Shortcut automations call this: {"status": "home"} or {"status": "away"}."""
        d = await req.json()
        return JSONResponse(presence.set_status(str(d.get("status", "home")), source=d.get("source", "phone")))

    @app.post("/api/ask")
    async def api_ask(req: Request):
        """Text in, text out. Handy for Siri Shortcuts: POST {"text": "..."}."""
        d = await req.json()
        BUS.emit({"type": "transcript", "text": d.get("text", "")})
        text = await core.handle_utterance(d.get("text", ""), source=d.get("source", "shortcut"), speak=bool(d.get("speak", True)))
        return JSONResponse({"reply": text})

    return app


# ------------------------------------------------------------ Up Next tab
AGENDA_EVENT_DAYS = 3
AGENDA_EVENT_MAX = 12


def _event_label(e: dict) -> tuple[str, str]:
    """A timetable event's own title is machine noise ("COMP394301 - COMP394301/LEC 1/01 <14-18>"),
    but MyTimetable puts the readable module name and session type in the body."""
    body = e.get("body") or ""
    mod = re.search(r"Module Name:\s*(.+)", body)
    kind = re.search(r"Activity/Session Type:\s*(.+)", body)
    if mod:
        return mod.group(1).strip(), (kind.group(1).strip() if kind else "")
    return (e.get("title") or "Untitled").strip(), ""


def _when_label(start: str, all_day: bool, now: datetime) -> str:
    try:
        dt = datetime.strptime(start[:16], "%Y-%m-%dT%H:%M")
    except ValueError:
        return start
    day = {0: "Today", 1: "Tomorrow"}.get((dt.date() - now.date()).days) or dt.strftime("%a %d %b").replace(" 0", " ")
    if all_day:
        return day
    return day + " · " + dt.strftime("%I:%M %p").lstrip("0").replace(" 0", " ")


def _gather_desk(fresh: bool = False) -> dict:
    """The desk: modules, coursework, this week's tasks, notes, the month, and study time.

    Each section is gathered in its own try, because one slow or unhappy source -- the calendar is
    the usual suspect -- should cost its own panel and nothing else. A desk missing one card is
    far better than a blank screen.
    """
    from . import courses, habits, student, study
    from . import reminders as rem
    from .integrations import calendars as cal
    now = datetime.now()
    out: dict = {"now": now.strftime("%Y-%m-%dT%H:%M:%S"),
                 "day": f"{now:%A} {now.day} {now:%B}"}

    try:
        out["courses"] = courses.all_courses()
        from . import workspace
        for c in out["courses"]:
            left = workspace.get(c.get("name") or c.get("short") or "")
            if left:
                c["left_off"] = {**left[0], "ago": workspace.ago(left[0])}
    except Exception:
        log.warning("desk: courses unavailable", exc_info=True)
        out["courses"] = []

    try:
        out["deadlines"] = student.list_deadlines(days=180, include_done=True)
    except Exception:
        log.warning("desk: deadlines unavailable", exc_info=True)
        out["deadlines"] = []

    # "Tasks this week" in the template is a typed checklist. Here it is the things that are
    # genuinely outstanding: habits not done today, and reminders due in the next seven days.
    tasks = []
    today = now.strftime("%Y-%m-%d")
    try:
        for h in habits.list_all():
            if h.get("done") != today:
                tasks.append({"id": f"habit:{h['name']}", "text": h.get("text") or h["name"],
                              "kind": "habit", "when": "today", "done": False})
    except Exception:
        log.debug("desk: habits unavailable", exc_info=True)
    try:
        week = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
        for r in rem.list_all():
            if now.strftime("%Y-%m-%dT%H:%M") <= r["when"] <= week:
                tasks.append({"id": f"rem:{r.get('id', '')}", "text": r["text"], "kind": "reminder",
                              "when": _when_label(r["when"], False, now), "done": False})
    except Exception:
        log.debug("desk: reminders unavailable", exc_info=True)
    out["tasks"] = tasks[:14]

    try:
        out["notes"] = student.find_notes(limit=12)
    except Exception:
        log.warning("desk: notes unavailable", exc_info=True)
        out["notes"] = []

    # The month, as the calendar card draws it: one entry per event, already in local time.
    try:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + timedelta(days=42))
        evs = []
        # Calendars he told me to ignore (a shared or partner calendar, ...): drawn grey, everything else in colour.
        ignored = [str(q).lower() for q in ((CONFIG.get("calendars") or {}).get("quiet") or []) if q]
        for e in cal.upcoming(start=start, end=end, max_age=0 if fresh else 300)[:160]:
            title, kind = _event_label(e)
            src = (e.get("source") or "")
            evs.append({"title": title, "start": e["start"], "all_day": bool(e.get("all_day")),
                        "where": e.get("location") or "", "kind": kind,
                        "calendar": src, "muted": any(q in src.lower() for q in ignored)})
        out["events"] = evs
    except Exception:
        log.warning("desk: calendars unavailable", exc_info=True)
        out["events"] = []
        out["events_error"] = True

    try:
        out["study"] = {"summary": study.summary(7), "now": study.status()}
    except Exception:
        log.debug("desk: study unavailable", exc_info=True)
        out["study"] = {}

    try:
        from . import network as net, planner
        out["plan"] = planner.overview()
        from . import ventures
        out["ventures"] = ventures.list_all()
        out["habits"] = [{"name": h["name"], "text": h.get("text") or h["name"], "streak": habits.streak(h),
                          "done_today": h.get("done") == today} for h in habits.list_all()]
        out["people"] = net.standing()
    except Exception:
        log.warning("desk: planner unavailable", exc_info=True)
        out["plan"], out["habits"], out["people"], out["ventures"] = {}, [], [], []

    return out


def _gather_minerva_week() -> dict:
    from . import planner, student
    now = datetime.now()
    sunday = (now + timedelta(days=6 - now.weekday())).strftime("%Y-%m-%dT23:59")
    ups = sorted((u for u in planner.list_items("update") if u.get("area") == "minerva" and not u.get("done")),
                 key=lambda u: (u.get("date") or "", u.get("added") or ""), reverse=True)
    updates = [{"title": u["title"], "sub": u.get("module", ""), "date": u.get("date", "")} for u in ups[:6]]
    todo = [{"title": d["title"], "sub": d["module"], "due": d["due"], "when": d["when"],
             "urgent": d["when"].startswith("overdue") or "hours" in d["when"] or "1 day" in d["when"]}
            for d in student.list_deadlines(days=7) if d.get("due_iso") and d["due_iso"] <= sunday]
    return {"updates": updates, "todo": todo}


def _gather_agenda() -> dict:
    """Runs off the event loop: the calendar read goes out to Google, iCloud and Outlook."""
    from . import habits, student
    from . import network as net
    from .integrations import calendars as cal
    now = datetime.now()
    groups: list[dict] = []

    deadlines = [{"title": d["title"], "meta": d["module"], "sub": d["due"], "status": d["when"],
                  "urgent": d["when"].startswith("overdue") or "hours" in d["when"]}
                 for d in student.list_deadlines(days=120)]
    groups.append({"key": "deadlines", "label": "Deadlines", "icon": "doc", "items": deadlines,
                   "empty": "Nothing due. Deadlines you give me show up here."})

    events: list[dict] = []
    try:
        for e in cal.upcoming(start=now, end=now + timedelta(days=AGENDA_EVENT_DAYS), max_age=120)[:AGENDA_EVENT_MAX]:
            title, kind = _event_label(e)
            events.append({"title": title, "meta": _when_label(e["start"], e.get("all_day", False), now),
                           "sub": " · ".join(x for x in (kind, e.get("location") or "") if x), "status": ""})
    except Exception:
        log.warning("agenda: calendars unavailable", exc_info=True)
        events.append({"title": "Calendars did not answer", "meta": "", "sub": "", "status": "retry"})
    groups.append({"key": "events", "label": f"Next {AGENDA_EVENT_DAYS} days", "icon": "calendar", "items": events,
                   "empty": "Nothing in the diary."})

    reminders = [{"title": r["text"], "meta": _when_label(r["when"], False, now),
                  "sub": "repeats " + r["repeat"] if r.get("repeat") else "",
                  "status": "alarm" if r.get("mode") == "alarm" else ""}
                 for r in rem.list_all() if r["when"] >= now.strftime("%Y-%m-%dT%H:%M")]
    groups.append({"key": "reminders", "label": "Reminders", "icon": "reminder", "items": reminders,
                   "empty": "No reminders set."})

    today = now.strftime("%Y-%m-%d")
    pending = [{"title": h["text"], "meta": h["name"], "sub": "", "status": "not yet"}
               for h in habits.list_all() if h.get("done") != today]
    groups.append({"key": "habits", "label": "Habits", "icon": "task", "items": pending,
                   "empty": "All done for today."})

    asks = [{"title": f["text"], "meta": f["name"], "sub": "", "status": ""} for f in net.open_follow_ups()]
    groups.append({"key": "asks", "label": "To ask people", "icon": "person", "items": asks,
                   "empty": "Nothing outstanding."})

    return {"generated": now.strftime("%I:%M %p").lstrip("0"),
            "count": sum(len(g["items"]) for g in groups), "groups": groups}
