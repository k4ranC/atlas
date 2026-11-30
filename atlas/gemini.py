"""Gemini: the second brain, for when Claude is unavailable and for what Claude cannot see.

Three jobs, all of which came out of what actually goes wrong.

The first is the one the log argues for. Claude Code runs on a subscription with session and weekly
limits, and when one is reached Atlas simply stops being able to think -- mid-task, with no notice
beyond an error. Gemini takes over at that point. It is given the same tools, so it can still read
mail, check the calendar, set a reminder or look at the screen; the voice and the HUD never know
the difference.

The second is video. Claude reads images, so a video he drops in gets sampled into six stills by
ffmpeg and I reason about the stills. Gemini watches the file. The same goes for a document too
long to sit comfortably in a turn.

The third is simply being able to ask for it: "use Gemini" switches the brain over and it stays
there, which is the only honest way to compare the two.

The tools are not re-declared here. Atlas's MCP server already describes all of them, so this
reads that description and converts it into Gemini's function-declaration dialect once, at
startup. A tool added to tools_server.py is a tool Gemini can use, with nothing else to change.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import time
from pathlib import Path

from .config import CONFIG, load_secrets

log = logging.getLogger("atlas.gemini")

MAX_ROUNDS = 14              # tool-call rounds in one turn, before it has to answer with words
MAX_HISTORY = 24             # messages kept when Gemini is the standing brain
UPLOAD_TIMEOUT = 300.0       # a long video can take a while to process on Google's side
INLINE_LIMIT = 18 * 1024 * 1024   # bigger than this goes through the Files API rather than inline
STICKY_SECONDS = 300.0       # how long a model that answered stays at the front of the queue

# JSON Schema keys Gemini's function declarations do not accept. Dropped rather than translated:
# every one of them is either cosmetic (title) or already enforced on the Python side (default).
STRIP = ("title", "default", "additionalProperties", "$schema", "examples")

# Tools that exist only to ask Gemini something. Claude needs them; Gemini is already here.
SELF_TOOLS = ("watch_video", "read_long_document")

# The persona is written for Claude, whose prose streams out as one continuous answer. Here each
# tool round produces its own chunk and they are joined, so "say what you're about to do, then do
# it" turns into a reply that announces itself and then answers. This is the difference, and
# nothing else: he is talking to Atlas, and which engine is behind it is not his problem.
GEMINI_ADDENDUM = """

## This turn
You are running on Gemini rather than Claude, because he asked for it or because Claude's
allowance ran out. Nothing else changes: you are still Atlas, and you still have your own tools.
Two differences in how you write. Do not announce what you are about to do before using a tool —
use it and then answer, in one piece. And do not introduce yourself or mention Gemini; he knows
who he is talking to, and says so only if he asks which engine answered."""


class Gemini:
    """A second brain with the same hands. Safe to construct with no key; it reports unavailable."""

    def __init__(self) -> None:
        cfg = CONFIG.get("gemini", {}) or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.model = str(cfg.get("model", "gemini-3.8-flash"))
        self.vision_model = str(cfg.get("vision_model", "") or self.model)
        self._client = None
        self._declarations = None
        self._history: list = []
        self._lock = asyncio.Lock()
        self._working: tuple[str, float] = ("", 0.0)   # the model that last answered, and when
        self._key_checked = False
        self._key = ""

    # ------------------------------------------------------------------ availability
    @property
    def key(self) -> str:
        """The API key, from secrets.yaml or the environment. Looked up once."""
        if not self._key_checked:
            self._key_checked = True
            try:
                self._key = str((load_secrets().get("gemini", {}) or {}).get("api_key", "") or "")
            except Exception:
                log.debug("could not read the Gemini key from secrets", exc_info=True)
            self._key = self._key or os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
        return self._key

    @property
    def available(self) -> bool:
        return bool(self.enabled and self.key)

    def _ensure_client(self):
        if self._client is None:
            from google import genai
            self._client = genai.Client(api_key=self.key)
        return self._client

    def forget(self) -> None:
        """Drop the conversation. Used when the brain switches back to Claude."""
        self._history = []

    # ------------------------------------------------------------------ the tool surface
    async def declarations(self) -> list:
        """Atlas's MCP tools, translated into Gemini function declarations. Built once."""
        if self._declarations is not None:
            return self._declarations
        from google.genai import types
        from .tools_server import mcp
        out, skipped = [], []
        for tool in await mcp.list_tools():
            if tool.name in SELF_TOOLS:
                continue                  # handing Gemini the tools that call Gemini achieves nothing
            try:
                params = _to_gemini_schema(tool.inputSchema)
                out.append(types.FunctionDeclaration(
                    name=tool.name,
                    description=(tool.description or tool.name).strip()[:1024],
                    parameters=params or None))
            except Exception as e:
                skipped.append(f"{tool.name} ({e})")
        if skipped:
            log.info("%d tool(s) Gemini cannot be given: %s", len(skipped), "; ".join(skipped[:4]))
        log.info("Gemini has %d of Atlas's tools", len(out))
        self._declarations = out
        return out

    async def _call_tool(self, name: str, args: dict) -> str:
        """Run one of Atlas's own tools and return its result as text."""
        from .tools_server import mcp
        try:
            result = await mcp.call_tool(name, args or {})
        except Exception as e:
            log.info("Gemini's call to %s failed: %s", name, str(e)[:160])
            return f"error: {e}"
        return _result_text(result)

    # ------------------------------------------------------------------ a turn
    async def ask(self, text: str, system: str = "", on_text=None, keep_history: bool = True) -> str:
        """One user turn, with tools, exactly as the Claude brain handles one.

        on_text is called with each piece of prose as it is produced, so Atlas can start speaking
        before the tool work is finished, the same way he does on Claude.
        """
        if not self.available:
            return ""
        from google.genai import types
        async with self._lock:
            client = self._ensure_client()
            tools = [types.Tool(function_declarations=await self.declarations())]
            cfg = types.GenerateContentConfig(
                tools=tools,
                system_instruction=((system + GEMINI_ADDENDUM) if system else None),
                # Atlas runs the loop itself: it has to see each tool call to put it on the HUD,
                # and to stop a turn that is going nowhere.
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            history = list(self._history) if keep_history else []
            history.append(types.Content(role="user", parts=[types.Part(text=text)]))

            said: list[str] = []
            for rnd in range(MAX_ROUNDS):
                try:
                    resp = await self._generate(client, history, cfg)
                except Exception as e:
                    log.warning("Gemini request failed: %s", str(e)[:200])
                    return " ".join(said) or ""

                parts = _parts_of(resp)
                if not parts:
                    break
                history.append(types.Content(role="model", parts=parts))

                prose = " ".join(p.text.strip() for p in parts if getattr(p, "text", None))
                calls = [p.function_call for p in parts if getattr(p, "function_call", None)]
                if prose:
                    said.append(prose)
                    if on_text:
                        await _maybe_await(on_text(prose))
                if not calls:
                    break

                # Everything the model asked for in this round runs together, as it would on Claude.
                results = await asyncio.gather(*[
                    self._call_tool(c.name, dict(c.args or {})) for c in calls])
                history.append(types.Content(role="user", parts=[
                    types.Part(function_response=types.FunctionResponse(
                        name=c.name, response={"result": r[:12000]}))
                    for c, r in zip(calls, results)]))
            else:
                log.info("Gemini used all %d tool rounds without finishing", MAX_ROUNDS)

            if keep_history:
                self._history = _clean_tail(history, MAX_HISTORY)
            return " ".join(s for s in said if s).strip()

    async def _generate(self, client, contents, cfg, models: list[str] | None = None):
        """One request, retried, and failing over to a sibling model if this one is swamped.

        This matters more here than it would anywhere else: the whole point of Gemini in Atlas is
        to be the thing that still works when Claude has run out, so a single 503 from a popular
        model must not be the end of it. Google returns 503 UNAVAILABLE on a busy model routinely
        -- it is a queue, not a fault -- and an older Flash answers perfectly well.
        """
        last = None
        for model in models or self._model_chain():
            # A busy model and a spent one need opposite treatment. 503 means a queue, so waiting
            # a moment and asking again usually works. 429 means this model's free allowance is
            # gone for the day, and no amount of waiting will change that -- so move on at once
            # rather than spending four seconds proving it three times.
            for attempt in range(3):
                try:
                    out = await asyncio.to_thread(
                        client.models.generate_content, model=model, contents=contents, config=cfg)
                    self._working = (model, time.time())
                    return out
                except Exception as e:
                    last = e
                    if _is_quota(e):
                        log.info("%s has no allowance left today; trying the next model", model)
                        break
                    if not _worth_retrying(e):
                        raise
                    await asyncio.sleep(1.5 * (attempt + 1))
            else:
                log.info("%s is busy; trying the next model", model)
        raise last or RuntimeError("every Gemini model is out of allowance or unreachable")

    def _model_chain(self, first: str = "") -> list[str]:
        """The preferred model, then the rest, in order.

        When a model has just been found busy, every subsequent tool round in the same turn would
        otherwise pay the same three failed attempts again -- four and a half seconds each, on a
        turn that may take ten rounds. So whichever model last answered goes to the front for a
        few minutes. The configured model is still tried first once that lapses, because a demand
        spike passes and he should drift back to the one he chose.
        """
        cfg = CONFIG.get("gemini", {}) or {}
        head = first or self.model
        chain = [head] + [m for m in (cfg.get("fallback_models") or []) if m != head]
        name, when = self._working
        if name and not first and time.time() - when < STICKY_SECONDS:
            chain = [name] + [m for m in chain if m != name]
        return [m for m in chain if m]

    # ------------------------------------------------------------------ looking at things
    async def look(self, paths: list[str], question: str = "") -> str:
        """Watch a video, or read a document too long to hand round in a conversation.

        This is the one thing Gemini does that Claude cannot: video arrives as video rather than as
        a handful of stills pulled out of it, so anything that happens between the samples -- which
        is most of what a video is -- is actually seen.
        """
        if not self.available:
            return ""
        from google.genai import types
        client = self._ensure_client()
        parts: list = []
        for p in paths[:4]:
            f = Path(p)
            if not f.is_file():
                continue
            try:
                mime = _mime(f)
                # Video always goes through the Files API, however small. Inlining it means pushing
                # the whole clip up inside the request on every attempt, which is slow enough to
                # look like a hang and has to be re-sent if anything needs retrying; uploaded once,
                # it is a short URI the model can be pointed at.
                if mime.startswith("video/") or f.stat().st_size > INLINE_LIMIT:
                    parts.append(await self._upload(client, f))
                else:
                    parts.append(types.Part.from_bytes(data=f.read_bytes(), mime_type=mime))
            except Exception:
                log.exception("could not hand %s to Gemini", f.name)
        if not parts:
            return ""
        parts.append(types.Part(text=question or "Describe what is in this, concisely."))
        try:
            resp = await self._generate(client, [types.Content(role="user", parts=parts)],
                                        None, models=self._model_chain(self.vision_model))
        except Exception as e:
            log.warning("Gemini could not look at that: %s", str(e)[:200])
            return ""
        return " ".join(p.text.strip() for p in _parts_of(resp) if getattr(p, "text", None)).strip()

    async def _upload(self, client, f: Path):
        """Hand a large file to the Files API and wait for Google to finish processing it.

        A video is not usable the moment it finishes uploading -- it sits in PROCESSING while it is
        prepared, and referencing it before that fails. So this waits, with a ceiling, rather than
        letting a long clip turn into a confusing error.
        """
        from google.genai import types
        up = await asyncio.to_thread(client.files.upload, file=str(f))
        deadline = time.time() + UPLOAD_TIMEOUT
        while getattr(up.state, "name", str(up.state)) == "PROCESSING" and time.time() < deadline:
            await asyncio.sleep(2.0)
            up = await asyncio.to_thread(client.files.get, name=up.name)
        if getattr(up.state, "name", str(up.state)) == "FAILED":
            raise RuntimeError(f"Google could not process {f.name}")
        return types.Part.from_uri(file_uri=up.uri, mime_type=up.mime_type)


# ---------------------------------------------------------------------- helpers
def _clean_tail(history: list, keep: int) -> list:
    """The last `keep` messages, starting at a turn Gemini will accept as the beginning.

    A plain history[-keep:] can begin in the middle of a tool call: with the model's function call
    first, or the function response that answers a call that was cut off. Gemini rejects either
    with 400 "function call turn comes immediately after a user turn", and since it happens only
    once the conversation passes the limit, it showed up exactly when the fallback was needed --
    the first three times Claude's allowance ran out. So drop leading turns until one is a person
    speaking: a user turn with text in it and no function response.
    """
    tail = history[-keep:]
    for i, c in enumerate(tail):
        parts = getattr(c, "parts", None) or []
        if getattr(c, "role", "") == "user" and any(getattr(p, "text", None) for p in parts)                 and not any(getattr(p, "function_response", None) for p in parts):
            return tail[i:]
    return []                       # nothing clean to start from: a fresh start beats a rejected request


def _to_gemini_schema(schema: dict) -> dict:
    """JSON Schema as the MCP server describes it -> the subset Gemini's declarations accept.

    Two real differences. Gemini rejects the bookkeeping keys Pydantic emits (title, default), and
    it has no union type. A union is collapsed to a string, which works because the tools that have
    one were written to accept a JSON string anyway -- show_card's `lines` takes a list, a mapping
    or a string, and parses whichever it is given.
    """
    if not isinstance(schema, dict):
        return {}
    out = {k: v for k, v in schema.items() if k not in STRIP}

    if "anyOf" in out:
        options = [o for o in out.pop("anyOf") if isinstance(o, dict)]
        concrete = [o for o in options if o.get("type") not in (None, "null")]
        if len(concrete) == 1:
            merged = _to_gemini_schema(concrete[0])
            merged.setdefault("description", out.get("description", ""))
            if len(options) > len(concrete):
                merged["nullable"] = True
            return {k: v for k, v in merged.items() if v != ""}
        out["type"] = "string"
        hint = "JSON (" + " or ".join(sorted({str(o.get("type")) for o in concrete})) + ") as a string"
        out["description"] = (out.get("description", "") + f" — {hint}").strip(" —")

    t = out.get("type")
    if t == "object":
        props = out.get("properties")
        out["properties"] = {k: _to_gemini_schema(v) for k, v in (props or {}).items()}
        if not out["properties"]:
            # An object with no described properties is rejected; it is also meaningless here.
            out.pop("properties")
            out["type"] = "string"
    elif t == "array":
        # Gemini insists an array says what it holds; the MCP schema often leaves `items` empty
        # because the Python signature was list[Any].
        items = _to_gemini_schema(out.get("items") or {})
        out["items"] = items if items.get("type") else {"type": "string"}
    elif t is None:
        out["type"] = "string"
    return out


RETRYABLE = ("503", "429", "unavailable", "overloaded", "high demand", "resource_exhausted",
             "deadline", "timeout", "internal error", "500")


def _is_quota(e: Exception) -> bool:
    """This model's allowance is spent. Waiting does not help; a different model does."""
    text = str(e).lower()
    return "429" in text or "resource_exhausted" in text or "quota" in text


def _worth_retrying(e: Exception) -> bool:
    """A busy model or a wobble, as opposed to a bad key or a malformed request."""
    text = str(e).lower()
    if any(k in text for k in ("api key", "permission", "unauthenticated", "invalid argument", "not found")):
        return False
    return any(k in text for k in RETRYABLE)


def _parts_of(resp) -> list:
    """The content parts of a response, whatever shape it came back in."""
    try:
        for cand in resp.candidates or []:
            parts = getattr(cand.content, "parts", None)
            if parts:
                return list(parts)
    except Exception:
        log.debug("could not read the Gemini response", exc_info=True)
    return []


def _result_text(result) -> str:
    """An MCP tool's return value as plain text for a function response."""
    # FastMCP hands back either a list of content blocks or (blocks, structured) depending on the
    # tool; and a block may be text, an image, or something else entirely.
    if isinstance(result, tuple) and result:
        result = result[0]
    if isinstance(result, (str, int, float)):
        return str(result)
    out = []
    for block in result if isinstance(result, (list, tuple)) else [result]:
        text = getattr(block, "text", None)
        if text:
            out.append(str(text))
        elif getattr(block, "data", None) is not None:
            out.append("[an image, which I cannot pass on here]")
        elif isinstance(block, dict):
            out.append(json.dumps(block, default=str))
        elif block is not None:
            out.append(str(block))
    return "\n".join(out)[:12000] or "done"


def _mime(f: Path) -> str:
    ext = f.suffix.lower()
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
            ".gif": "image/gif", ".heic": "image/heic", ".bmp": "image/bmp",
            ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
            ".avi": "video/x-msvideo", ".mkv": "video/x-matroska", ".m4v": "video/mp4",
            ".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/markdown",
            ".csv": "text/csv", ".mp3": "audio/mpeg", ".wav": "audio/wav",
            }.get(ext, "application/octet-stream")


async def _maybe_await(value):
    if asyncio.iscoroutine(value):
        return await value
    return value


GEMINI = Gemini()
