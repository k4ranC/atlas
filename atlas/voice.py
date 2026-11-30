"""Text to speech. Free Microsoft neural voice via edge-tts, with an offline fallback per platform
(SAPI on Windows, the built-in `say` on macOS) for when there is no internet."""
from __future__ import annotations
import asyncio
import base64
import logging
import os
import subprocess
from pathlib import Path
import re
import threading
import time
from collections import deque, OrderedDict
import numpy as np
import sounddevice as sd

from .bus import BUS
from .config import CONFIG, IS_MAC

log = logging.getLogger("atlas.voice")

MAX_AHEAD = 3   # sentences allowed to synthesise concurrently while the current one plays
CACHE_SIZE = 48         # rendered short phrases kept in memory (a few MB at most)
CACHE_MAX_CHARS = 90    # only stock lines and short confirmations are worth caching

MD_JUNK = re.compile(r"[*_`#>\[\]]+|\(https?://\S+\)|https?://\S+")


def _pronunciations() -> list[tuple[re.Pattern, str]]:
    """Respellings applied only to the audio, never to what is shown: voice.pronounce maps a written word
    to how it should sound ("Karan" -> "Curran")."""
    table = (CONFIG.get("voice", {}) or {}).get("pronounce") or {}
    return [(re.compile('(?<![A-Za-z])' + re.escape(str(w)) + '(?![A-Za-z])', re.I), str(r)) for w, r in table.items()]


def for_speech(text: str) -> str:
    for pat, repl in _pronunciations():
        text = pat.sub(repl, text)
    return text


def clean_for_speech(text: str) -> str:
    text = MD_JUNK.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


class Voice:
    def __init__(self) -> None:
        cfg = CONFIG.get("voice", {})
        self.engine = cfg.get("engine", "edge")
        self.voice = cfg.get("edge_voice", "en-GB-RyanNeural")
        self.rate = cfg.get("rate", "+0%")
        self.output_device = _find_device(cfg.get("output_device"), kind="output")
        # Two-stage pipeline: sentence N+1 is synthesised while sentence N is still playing.
        self.queue: asyncio.Queue[tuple[int, str]] = asyncio.Queue()   # text waiting to be synthesised
        self._ready: asyncio.Queue[tuple] = asyncio.Queue()            # synthesis jobs, in speaking order
        self._slots = asyncio.Semaphore(MAX_AHEAD)                     # caps how many sentences synthesise at once
        self.speaking = threading.Event()
        self._gen = 0                     # bumped by stop(); work from an older generation is dropped
        self._pending = 0                 # utterances between say() and finished/dropped
        self._loop: asyncio.AbstractEventLoop | None = None
        self._workers: list[asyncio.Task] = []
        self._inflight: dict[asyncio.Future, int] = {}                 # synthesis job -> generation it belongs to
        self._out: sd.OutputStream | None = None                       # kept open between back-to-back sentences
        self._out_rate = 0
        self._edge_failures = 0
        self._edge_retry_at = 0.0
        self.recent: deque[str] = deque(maxlen=8)   # last things said, for the echo guard
        self._cache: "OrderedDict[str, tuple]" = OrderedDict()   # pre-rendered short phrases
        self.output_muted = False         # when True, the laptop's speakers stay silent; other devices still get the audio
        self.on_finished: list = []       # callbacks fired when the queue drains

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._workers = [asyncio.create_task(self._synth_loop()), asyncio.create_task(self._play_loop())]

    async def say(self, text: str) -> None:
        text = clean_for_speech(text)
        if text:
            self.recent.append(text)          # echo guard: lets the ears recognise Atlas's own voice coming back in
            self._pending += 1
            self.speaking.set()
            await self.queue.put((self._gen, text))

    def sounds_like_me(self, heard: str) -> bool:
        """True if `heard` is mostly a transcript of something Atlas just said (speaker → mic echo)."""
        from difflib import SequenceMatcher
        h = heard.lower().strip()
        if len(h) < 8:
            return False
        for said in self.recent:
            s = said.lower()
            if h in s or SequenceMatcher(None, h, s).ratio() > 0.6:
                return True
        return False

    def stop(self) -> None:
        """Barge-in: drop everything queued or in flight and stop playback now."""
        self._gen += 1
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._cancel_synth)
            except RuntimeError:
                pass
        try:
            sd.stop()
        except Exception:
            pass

    def _cancel_synth(self) -> None:
        for job, gen in list(self._inflight.items()):
            if gen != self._gen and not job.done():
                job.cancel()

    async def wait_until_done(self) -> None:
        # A hung speaker write or Windows-voice render never finishes its sentence, so _pending never reaches 0 and the
        # caller (which holds the utterance lock) blocks every later message with the orb spinning. No sentence takes
        # 45s, so no progress that long means it is stuck: drop it and carry on.
        last, seen = time.monotonic(), self._pending
        while self._pending > 0:
            await asyncio.sleep(0.05)
            if self._pending != seen:
                last, seen = time.monotonic(), self._pending
            elif time.monotonic() - last > 45:
                log.warning("voice stalled with %d sentence(s) pending; dropping them", self._pending)
                self.stop()
                self._pending = 0
                self.speaking.clear()
                break

    # ------------------------------------------------------------------ workers
    async def _synth_loop(self) -> None:
        while True:
            gen, text = await self.queue.get()
            if gen != self._gen:
                self._finish_one()
                continue
            await self._slots.acquire()
            job = asyncio.ensure_future(self._synthesize(text))
            self._inflight[job] = gen
            job.add_done_callback(lambda j: self._inflight.pop(j, None))
            await self._ready.put((gen, text, job))

    async def _play_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            gen, text, job = await self._ready.get()
            try:
                if gen != self._gen:
                    job.cancel()
                    continue
                try:
                    pcm, rate, mp3 = await job
                except asyncio.CancelledError:
                    if gen == self._gen:
                        raise             # the worker itself is being cancelled, not a barge-in
                    continue
                except Exception:
                    log.exception("tts failed")
                    continue
                if gen == self._gen and pcm is not None:
                    BUS.emit({"type": "state", "state": "speaking"})
                    BUS.emit({"type": "speaking_text", "text": text})
                    if mp3:
                        BUS.emit({"type": "audio", "mime": "audio/mpeg", "b64": base64.b64encode(mp3).decode()})
                    # muted means the laptop's own speakers; the Mac and phone have their own switch and still get the audio
                    if not self.output_muted:
                        await loop.run_in_executor(None, self._play, pcm, rate, gen)
            except Exception:
                log.exception("tts playback failed")
            finally:
                self._slots.release()
                self._finish_one()

    def _close_out(self, drain: bool = True) -> None:
        """Release the speaker stream without clipping the end of a sentence.

        write() returns once audio is queued, not once it has been heard, so the last few
        hundred milliseconds are still in the buffer when the last write finishes. close() throws
        that away; stop() plays it out first. It runs on its own thread because waiting for the
        buffer to drain must not stall the event loop. abort=True is for a dead device.
        """
        out, self._out = self._out, None
        if out is None:
            return

        def _release() -> None:
            try:
                out.stop() if drain else out.abort()
            except Exception:
                log.debug("stopping output stream failed", exc_info=True)
            finally:
                try:
                    out.close()
                except Exception:
                    log.debug("closing output stream failed", exc_info=True)

        threading.Thread(target=_release, daemon=True, name="tts-release").start()

    def _finish_one(self) -> None:
        self._pending = max(0, self._pending - 1)
        if self._pending == 0:
            self._close_out()
            self.speaking.clear()
            BUS.go_idle()          # never blank the orb while the mic is still recording
            for cb in list(self.on_finished):
                try:
                    cb()
                except Exception:
                    log.exception("on_finished callback failed")

    async def prewarm(self, phrases) -> None:
        """Render Atlas's stock lines once, so the acknowledgement that opens a reply is instant
        instead of waiting on a fresh request to the speech service (roughly a second each time)."""
        for p in phrases:
            try:
                await self._synthesize(clean_for_speech(p))
            except Exception:
                log.debug("prewarm failed for %r", p, exc_info=True)
        log.info("voice cache warm (%d phrases)", len(self._cache))

    async def _synthesize(self, text: str):
        hit = self._cache.get(text)
        if hit is not None:
            self._cache.move_to_end(text)
            return hit
        if self.engine == "edge" and (self._edge_failures < 3 or time.monotonic() > self._edge_retry_at):
            try:
                mp3 = await asyncio.wait_for(self._edge(text), timeout=20)
                self._edge_failures = 0
                pcm, rate = _decode_mp3(mp3)
                return self._remember(text, (pcm, rate, mp3))
            except Exception as e:
                self._edge_failures += 1
                self._edge_retry_at = time.monotonic() + 300  # try the good voice again in five minutes, not never
                log.warning("edge-tts failed (%s), falling back to Windows voice", repr(e))   # str(e) is often empty
        pcm, rate = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, _mac_say if IS_MAC else _sapi, for_speech(text)), 30)
        return self._remember(text, (pcm, rate, None))

    def _remember(self, text: str, rendered: tuple):
        """Keep short, repeatable lines ("On it, sir.") so they never cost a round trip twice."""
        if len(text) <= CACHE_MAX_CHARS:
            self._cache[text] = rendered
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)
        return rendered

    async def _edge(self, text: str) -> bytes:
        import edge_tts
        com = edge_tts.Communicate(for_speech(text), self.voice, rate=self.rate)
        buf = bytearray()
        async for chunk in com.stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        if not buf:
            raise RuntimeError("edge-tts returned no audio")
        return bytes(buf)

    def _play(self, pcm: np.ndarray, rate: int, gen: int) -> None:
        if gen != self._gen:
            return
        # Stream in blocks so we can also drive the UI's waveform and stop mid-sentence.
        block = int(rate * 0.05)
        idx = 0
        if self._out is None or self._out_rate != rate:
            self._close_out()
            self._out = sd.OutputStream(samplerate=rate, channels=1, dtype="float32", device=self.output_device)
            self._out.start()
            self._out_rate = rate
        out = self._out
        try:
            while idx < len(pcm) and gen == self._gen:
                chunk = pcm[idx: idx + block]
                idx += block
                level = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0
                BUS.emit({"type": "level", "who": "atlas", "v": min(1.0, level * 4)})
                out.write(chunk.astype(np.float32))
        except Exception:
            self._close_out(drain=False)  # device went away; reopen on the next sentence
            raise

    def chime(self, kind: str = "wake", level: float = 1.0) -> None:
        """Short synthesized blip so you know Atlas heard you. `level` scales an alarm's insistence."""
        rate = 24000
        if kind == "wake":
            dur = 0.2
            t = np.linspace(0, dur, int(rate * dur), False)
            tone = 0.25 * np.sin(2 * np.pi * 660 * t) * np.exp(-t * 12) + 0.25 * np.sin(2 * np.pi * 990 * t) * np.exp(-t * 8)
        elif kind == "alarm":
            # Three rising pips, loud enough to wake someone, without touching the system volume.
            dur = 0.9
            t = np.linspace(0, dur, int(rate * dur), False)
            tone = np.zeros_like(t)
            for i, f in enumerate((740, 880, 1175)):
                seg = (t >= i * 0.3) & (t < i * 0.3 + 0.22)
                local = t[seg] - i * 0.3
                tone[seg] = np.sin(2 * np.pi * f * local) * np.exp(-local * 6)
            tone *= 0.55 * max(0.2, min(1.0, level))
        else:
            dur = 0.15
            t = np.linspace(0, dur, int(rate * dur), False)
            tone = 0.2 * np.sin(2 * np.pi * 440 * t) * np.exp(-t * 15)
        if kind == "alarm":
            # Pages on other devices (the Mac) play the audio events, so the chime must travel as one too.
            import io, wave
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
                w.writeframes((np.clip(tone, -1, 1) * 32767).astype("<i2").tobytes())
            BUS.emit({"type": "audio", "mime": "audio/wav", "b64": base64.b64encode(buf.getvalue()).decode()})
        try:
            sd.play(tone.astype(np.float32), rate, device=self.output_device)
        except Exception:
            log.debug("chime failed", exc_info=True)


def _decode_mp3(data: bytes) -> tuple[np.ndarray, int]:
    import miniaudio
    dec = miniaudio.decode(data, output_format=miniaudio.SampleFormat.FLOAT32, nchannels=1, sample_rate=24000)
    pcm = np.frombuffer(dec.samples, dtype=np.float32)
    return _trim_silence(pcm, dec.sample_rate), dec.sample_rate


def _trim_silence(pcm: np.ndarray, rate: int, threshold: float = 0.008, lead: float = 0.01, tail: float = 0.12) -> np.ndarray:
    """Neural voices pad every clip with a beat of silence; trimming it closes the gap between sentences."""
    loud = np.flatnonzero(np.abs(pcm) > threshold)
    if not len(loud):
        return pcm
    return pcm[max(0, loud[0] - int(rate * lead)): loud[-1] + int(rate * tail)]


def _mac_say(text: str) -> tuple[np.ndarray, int]:
    """macOS speaks offline through `say`. It writes AIFF, which soundfile-free numpy cannot read,
    so it is asked for raw little-endian 16-bit PCM at 22.05 kHz and read straight in."""
    import tempfile
    path = Path(tempfile.gettempdir()) / f"atlas_say_{os.getpid()}.raw"
    try:
        voice = str(CONFIG.get("voice", {}).get("mac_voice") or "Daniel")   # British male, ships with macOS
        subprocess.run(["say", "-v", voice, "--data-format=LEI16@22050", "-o", str(path), text],
                       capture_output=True, timeout=60)
        if not path.exists() or path.stat().st_size == 0:
            # the named voice may not be installed; fall back to whatever the system default is
            subprocess.run(["say", "--data-format=LEI16@22050", "-o", str(path), text],
                           capture_output=True, timeout=60)
        pcm = np.frombuffer(path.read_bytes(), dtype="<i2").astype(np.float32) / 32768.0
        return pcm, 22050
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _sapi(text: str) -> tuple[np.ndarray, int]:
    """Offline fallback: Windows built-in voice rendered to a WAV in memory."""
    import io, wave
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    try:
        voice = win32com.client.Dispatch("SAPI.SpVoice")
        stream = win32com.client.Dispatch("SAPI.SpMemoryStream")
        fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
        fmt.Type = 22  # SAFT22kHz16BitMono
        stream.Format = fmt
        voice.AudioOutputStream = stream
        for v in voice.GetVoices():
            if "George" in v.GetDescription() or "Hazel" in v.GetDescription():  # British voices if present
                voice.Voice = v
                break
        voice.Speak(text)
        raw = bytes(stream.GetData())
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return pcm, 22050
    finally:
        pythoncom.CoUninitialize()


def _find_device(name: str | None, kind: str):
    if not name:
        return None
    try:
        for i, d in enumerate(sd.query_devices()):
            ch = d["max_output_channels"] if kind == "output" else d["max_input_channels"]
            if ch > 0 and name.lower() in d["name"].lower():
                return i
    except Exception:
        pass
    log.warning("audio device %r not found, using default", name)
    return None
