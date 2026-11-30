"""Always-on listening: openWakeWord for "hey atlas", then Whisper for what you said."""
from __future__ import annotations
import asyncio
import logging
import re
import sys
import threading
from pathlib import Path
import time
from concurrent import futures
from typing import Callable, Awaitable

import numpy as np
import sounddevice as sd

from .bus import BUS
from .config import CONFIG, ROOT

log = logging.getLogger("atlas.ears")

RATE = 16000
BARGE_IN_THRESHOLD = 0.6  # wake-word score needed to interrupt Atlas mid-sentence; higher than normal so his own voice can't trip it
BLOCK = 1280  # 80 ms, what openWakeWord expects

# One worker is enough: speaker identification only ever runs for the utterance being transcribed.
_SPEAKERS = futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="speaker-id")



# ---------------------------------------------------------------- names Whisper gets wrong
_SP = CONFIG.get("speech", {}) or {}
# A name like "Karen" comes back as Corin, current, Koran... Biasing the decoder with hotwords does
# most of the work; this mops up what still slips through. Ordinary English words (current,
# theory) are only swapped when they sit where a name plainly belongs, never in normal speech.
_ALWAYS = {w.lower(): name for name, ws in (_SP.get("always_fix") or {}).items() for w in ws}
_IN_NAME = {w.lower(): name for name, ws in (_SP.get("name_fix") or {}).items() for w in ws}
# Only phrases that actually introduce a person. "and", "to" and "for" were tempting,
# but they turned "the weather and current conditions" into nonsense.
_LEADS = r"i'?m|i am|it'?s|it is|this is|my name is|name is|call me|hey|hi|hello"
# The lookahead stops one lead phrase swallowing the next: in "hey it's Sam" the name sits
# after "it's", so "hey" must not claim "it" and carry the real slot away with it.
_NAME_SLOT = re.compile(rf"\b({_LEADS})\s+(?!(?:{_LEADS})\b)([A-Za-z]+)\b", re.I)


def fix_names(text: str) -> str:
    if not text:
        return text
    if _ALWAYS:
        text = re.sub(r"\b[A-Za-z]+\b",
                      lambda m: _ALWAYS.get(m.group(0).lower(), m.group(0)), text)
    if _IN_NAME:
        def slot(m):
            lead, word = m.group(1), m.group(2)
            return f"{lead} {_IN_NAME[word.lower()]}" if word.lower() in _IN_NAME else m.group(0)
        text = _NAME_SLOT.sub(slot, text)
    return text


def strip_hotword_bleed(text: str, hotwords: str) -> str:
    """Drop the name list when Whisper emits it as if it were speech.

    Biasing the decoder with hotwords occasionally backfires: on a clip that is mostly silence or
    Atlas's own echo, it returns the hint list itself ("Sam Mum Atlas, what did you have..."),
    which then reaches the brain as a request. Only a run of two or more names is stripped, so
    genuinely addressing him by name ("Atlas, what time is it") is untouched.
    """
    if not text or not hotwords:
        return text
    names = {w.strip().lower() for w in hotwords.split() if w.strip()}
    toks = text.split()

    def is_name(tok: str) -> bool:
        return tok.strip(",.!?;:").lower() in names

    lead = 0
    while lead < len(toks) and is_name(toks[lead]):
        lead += 1
    if lead < 2:
        lead = 0

    # The list also arrives tacked onto the END of a real sentence, which is how it reached
    # the brain as part of a genuine request. Three names is the bar there rather than two,
    # because a sentence legitimately ending in a full name ("tell Sam Taylor") is ordinary
    # and must survive, while the hint list never shows up that short.
    tail = len(toks)
    while tail > lead and is_name(toks[tail - 1]):
        tail -= 1
    if len(toks) - tail < 3:
        tail = len(toks)

    return " ".join(toks[lead:tail]) if (lead or tail < len(toks)) else text


# Whisper was trained on subtitles, so when it is handed a clip with no speech in it, it does not
# return nothing -- it returns what a subtitle file usually says over silence. These are the phrases
# it reaches for, and a caption line in brackets is the same thing by another route.
# Deliberately not "okay", "yeah" or "yes": those are also how he answers a question Atlas just
# asked, and losing a real answer is worse than passing on the occasional stray one.
CAPTION_JUNK = {"you", "thank you", "thanks", "thank you very much", "thanks for watching",
                "thank you for watching", "please subscribe", "subscribe", "bye", "goodbye",
                "music", "applause", "silence", "the end", "hmm", "mm", "mhm", "uh", "um"}
_BRACKETED = re.compile(r"[\[\(][^\]\)]{0,40}[\]\)]")


def is_hallucination(text: str) -> bool:
    """True when a transcript is Whisper talking to itself rather than anyone talking to Atlas.

    Two failure modes, both of which look nothing like a request. The first is the subtitle reflex
    above. The second is a decoding loop: with nothing to go on the model latches onto a token and
    emits it until it runs out of room, which is where "shh shh shh shh ... children singing" comes
    from. Both are caught on the shape of the words, so this works the same whether the audio came
    from the microphone or from the browser.
    """
    t = (text or "").strip()
    if not t:
        return True
    bare = _BRACKETED.sub(" ", t).strip(" .!?,-…").lower()
    if not bare or bare in CAPTION_JUNK:
        return True

    words = [w.strip(" .,!?…").lower() for w in bare.split()]
    words = [w for w in words if w]
    if not words:
        return True

    # A loop: the same word over and over. Six in a row is well past anything said on purpose
    # ("no no no no no no"), and real speech never sustains it for longer.
    run = best = 1
    for a, b in zip(words, words[1:]):
        run = run + 1 if a == b else 1
        best = max(best, run)
    if best >= 6:
        return True

    # A longer loop over a short phrase, which the run test misses: "shh sh shh sh shh sh ...".
    if len(words) >= 12 and len(set(words)) <= max(3, len(words) // 8):
        return True

    return False


def looks_like_steady_noise(levels: list[float], floor: float, window: int = 60, max_cv: float = 0.22) -> bool:
    """True when the last few seconds are flat AND barely above the trigger: a fan, hum or distant TV.

    Speech rises and falls with every syllable; a steady source barely moves. But flatness alone is
    not enough to call it noise, because someone talking steadily for a few seconds also looks fairly
    flat, and cutting them off mid-sentence is far worse than recording a little room hum. So the
    quietness test does the real work: a source that keeps a recording alive without being speech
    hovers just above the threshold, while actual speech sits well clear of it.
    """
    if len(levels) < window:
        return False
    recent = levels[-window:]
    mean = sum(recent) / len(recent)
    if mean <= 0:
        return True
    if mean > floor * 2.0:
        return False                      # loud enough to be a voice: never cut this off
    var = sum((x - mean) ** 2 for x in recent) / len(recent)
    return (var ** 0.5) / mean < max_cv


class Transcriber:
    """faster-whisper wrapper, shared by the laptop mic and phone audio."""

    def __init__(self) -> None:
        cfg = CONFIG.get("speech", {})
        self.model_name = cfg.get("whisper_model", "small.en")
        self.device_pref = cfg.get("device", "auto")
        self.model = None
        self.device = "cpu"
        self._lock = threading.Lock()
        self._config_names = list(cfg.get("names") or [])

    @property
    def hotwords(self) -> str:
        """Names to nudge Whisper towards, at decode time rather than patching text after.
        Read fresh each time so somebody learned mid-conversation is spelled right immediately."""
        from .people import names as people_names
        try:
            learned = people_names()
        except Exception:
            learned = []
        seen, out = set(), []
        for n in self._config_names + learned:
            if n.lower() not in seen:
                seen.add(n.lower())
                out.append(n)
        return " ".join(out)

    def load(self) -> None:
        _add_cuda_dlls()
        from faster_whisper import WhisperModel
        attempts = []
        if self.device_pref in ("auto", "cuda"):
            attempts.append(("cuda", "float16"))
        attempts.append(("cpu", "int8"))
        for dev, ct in attempts:
            try:
                t0 = time.time()
                self.model = WhisperModel(self.model_name, device=dev, compute_type=ct)
                # warm up (and actually run the encoder) so CUDA problems surface here, not mid-conversation
                segs, _ = self.model.transcribe(np.zeros(RATE, dtype=np.float32), language="en", beam_size=1)
                list(segs)
                self.device = dev
                log.info("whisper %s loaded on %s in %.1fs", self.model_name, dev, time.time() - t0)
                return
            except Exception as e:
                log.warning("whisper on %s failed: %s", dev, str(e)[:200])
        raise RuntimeError("could not load whisper")

    def transcribe(self, audio: np.ndarray) -> str:
        if self.model is None:
            self.load()
        hot = self.hotwords
        with self._lock:
            segments, _ = self.model.transcribe(audio, language="en", beam_size=2, vad_filter=True,
                                                condition_on_previous_text=False,
                                                no_speech_threshold=0.55, log_prob_threshold=-1.0,
                                                hotwords=hot or None)
            # Whisper reports, per segment, how sure it is there was speech at all and how badly the
            # text compresses. Confident silence and text that compresses absurdly well are the two
            # signatures of invention, so those segments are dropped before they are joined up.
            kept = []
            for seg in segments:
                if getattr(seg, "no_speech_prob", 0.0) > 0.75 and getattr(seg, "avg_logprob", 0.0) < -0.6:
                    log.debug("dropping silent segment: %r", seg.text.strip()[:60])
                    continue
                if getattr(seg, "compression_ratio", 1.0) > 2.6:
                    log.debug("dropping repetitive segment: %r", seg.text.strip()[:60])
                    continue
                kept.append(seg.text.strip())
            raw = " ".join(kept).strip()
        text = fix_names(strip_hotword_bleed(raw, hot))
        if is_hallucination(text):
            log.info("ignoring non-speech transcript: %r", text[:80])
            return ""
        return text


class Ears(threading.Thread):
    def __init__(self, transcriber: Transcriber, on_utterance: Callable[[str], Awaitable[None]],
                 is_muted: Callable[[], bool], on_wake: Callable[[], None] | None = None,
                 on_window_expired: Callable[[], None] | None = None) -> None:
        super().__init__(daemon=True, name="ears")
        cfg = CONFIG.get("wake", {})
        sp = CONFIG.get("speech", {})
        self.transcriber = transcriber
        self.on_utterance = on_utterance
        self.is_muted = is_muted
        self.on_wake = on_wake
        self.on_window_expired = on_window_expired
        m = cfg.get("model", "hey_jarvis")   # a built-in name, a path to an .onnx, or a list of either
        # A relative path means "inside the install", not "wherever this was launched from", or the
        # wake word quietly fails to load when Atlas starts from a shortcut or a service.
        self.wake_models = [str(ROOT / x) if x.endswith(".onnx") and not Path(x).is_absolute() else x
                            for x in (m if isinstance(m, list) else [m])]
        self.threshold = float(cfg.get("threshold", 0.5))
        self.follow_up_seconds = float(cfg.get("follow_up_seconds", 6))
        self.question_follow_up_seconds = float(cfg.get("question_follow_up_seconds", 15))
        self.no_speech_seconds = float(cfg.get("no_speech_seconds", 10))   # how long to wait for you to start after the wake word
        self.min_speech_level = float(cfg.get("min_speech_level", 0.007))  # quietest block that can count as speech
        self.max_speech_level = float(cfg.get("max_speech_level", 0.016))  # ceiling, so a noisy room can't tune you out
        self.silence_seconds = float(sp.get("silence_seconds", 1.1))
        self.max_seconds = float(sp.get("max_utterance_seconds", 20))
        self.mic_device = _find_input(cfg.get("mic_device"))
        self._listen = threading.Event()   # cleared = microphone closed, not merely ignored
        self._listen.set()
        self._follow_up_until = 0.0
        self._follow_up_from = 0.0         # the window opens a beat late so the tail of Atlas's own voice can't trip it
        self._window_logged = True
        self.last_was_follow_up = False    # whether the utterance just handed on came from a follow-up window
        self._noise = 0.005
        self._oww = None
        self.ready = threading.Event()
        self.last_wav = None                 # most recent utterance audio, for voice enrolment
        self.ambient_sink = None             # set to take speech nobody addressed to Atlas (see plans.py)
        self._amb: list = []
        self._amb_start = 0.0
        self._amb_last = 0.0

    @property
    def listening(self) -> bool:
        return self._listen.is_set()

    def set_listening(self, on: bool) -> None:
        """Off actually closes the input stream, so Windows shows the mic as released."""
        if on:
            self._listen.set()
        else:
            self._listen.clear()

    def _speech_threshold(self) -> float:
        """How loud a block must be to count as you starting to speak.

        It tracks the room's noise floor, but the floor is capped: left uncapped it drifted above a
        normal speaking level (measured at 0.0174 while the user's voice was 0.0168), so they were never
        heard at all and the window simply expired. Recording a little room noise is harmless, since
        Whisper returns nothing for it; missing the start of a sentence is not.
        """
        return min(max(self.min_speech_level, self._noise * 2.5), self.max_speech_level)

    def arm_follow_up(self, seconds: float | None = None) -> None:
        now = time.time()
        self._follow_up_from = now + 0.8
        self._follow_up_until = now + 0.8 + (self.follow_up_seconds if seconds is None else seconds)
        self._window_logged = False
        log.info("follow-up window armed for %.0fs", self._follow_up_until - now)

    def run(self) -> None:
        try:
            self._load_wake()
        except Exception:
            log.exception("wake word model failed to load; voice wake disabled")
            return
        self.ready.set()
        while True:
            try:
                self._listen.wait()   # while off we hold no device at all
                self._loop()
            except sd.PortAudioError as e:
                # Plugging in or unplugging headphones tears the stream out from under us. It is
                # not a defect, it is Tuesday: say so at INFO, reopen on whatever is now the
                # default device, and do not leave the HUD claiming to be listening meanwhile.
                log.info("audio device changed (%s); reopening the microphone", str(e).split("[")[0].strip())
                BUS.emit({"type": "state", "state": "idle", "force": True})
                time.sleep(1.5)
            except Exception:
                log.exception("audio loop crashed, restarting in 3s")
                BUS.emit({"type": "state", "state": "idle", "force": True})
                time.sleep(3)

    def _load_wake(self) -> None:
        import openwakeword
        from openwakeword.model import Model
        builtin = [m for m in self.wake_models if not m.endswith(".onnx")]
        try:
            if builtin:
                openwakeword.utils.download_models(model_names=builtin)
        except Exception as e:
            log.debug("model download skipped: %s", e)
        self._oww = Model(wakeword_models=self.wake_models, inference_framework="onnx")
        log.info("wake word model ready: %s", self.wake_models)

    def _loop(self) -> None:
        with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK, device=self.mic_device) as stream:
            log.info("microphone open, listening on %s", sd.query_devices(self.mic_device or sd.default.device[0])["name"])
            n = 0
            while self._listen.is_set():
                data, _ = stream.read(BLOCK)
                pcm16 = data[:, 0]
                barge = False
                if self.is_muted():
                    # Only the wake word, held to a stricter bar than usual, may cut through Atlas's own speech.
                    n += 1
                    scores = self._oww.predict(pcm16)
                    if (max(scores.values()) if scores else 0.0) < max(self.threshold, BARGE_IN_THRESHOLD):
                        continue
                    log.info("wake word during speech: barge-in")
                    self._oww.reset()
                    barge = True
                rms = _rms(pcm16)
                self._noise = min(self._noise * 1.002 + 1e-6, max(self._noise * 0.999, rms) if rms < self._noise * 3 else self._noise)
                n += 1
                if n % 4 == 0:
                    BUS.emit({"type": "level", "who": "mic", "v": min(1.0, rms * 12)})

                woke = False
                if not self._window_logged and time.time() >= self._follow_up_until:
                    self._window_logged = True
                    log.info("follow-up window expired with no speech heard")
                    if self.on_window_expired:
                        try:
                            self.on_window_expired()
                        except Exception:
                            log.debug("window-expiry handler failed", exc_info=True)
                if barge:
                    woke = True
                elif time.time() < self._follow_up_until:
                    if time.time() >= self._follow_up_from and rms > self._speech_threshold():
                        woke = True
                        log.info("follow-up speech detected")
                else:
                    scores = self._oww.predict(pcm16)
                    score = max(scores.values()) if scores else 0.0
                    if score >= self.threshold:
                        woke = True
                        log.info("wake word detected (%.2f)", score)
                        self._oww.reset()
                if woke or not self.ambient_sink:
                    self._amb = []
                else:
                    self._ambient_feed(pcm16, rms)
                if woke:
                    was_follow_up = time.time() < self._follow_up_until
                    self.last_was_follow_up = was_follow_up
                    self._follow_up_until = 0
                    self._window_logged = True
                    if self.on_wake:
                        self.on_wake()
                    # On a follow-up, the block that tripped the detector already contains the first word,
                    # so keep it; after the wake word it is only the tail of "...Atlas" and would mislead Whisper.
                    audio = self._record_utterance(stream, preroll=pcm16.copy() if was_follow_up else None)
                    if audio is None:
                        BUS.emit({"type": "state", "state": "idle"})
                        continue
                    BUS.emit({"type": "state", "state": "transcribing"})
                    t0 = time.time()
                    # Who spoke is worked out alongside the transcription, not after it: both read the same
                    # clip and neither needs the other, so the slower of the two comes off the critical path.
                    ident = _SPEAKERS.submit(_identify_speaker, audio)
                    text = self.transcriber.transcribe(audio)
                    log.info("heard (%.1fs): %r", time.time() - t0, text)
                    if text:
                        self.last_wav = audio                    # kept so a voice can be enrolled from what was just said
                        try:
                            who, spk_score = ident.result(timeout=2.0)
                        except Exception:
                            who, spk_score = None, 0.0                           # never let speaker ID hold up a request
                        from .integrations import speaker as _spk
                        if not was_follow_up and _spk.rejects(who, spk_score):
                            log.info("ignored %r: the voice matched nobody enrolled", text)
                            BUS.emit({"type": "state", "state": "idle"})
                            continue
                        BUS.emit({"type": "transcript", "text": text, "speaker": who,
                                  "device": "MacBook" if sys.platform == "darwin" else "Windows laptop"})   # this machine's own mic
                        # Hand the request to the brain and go straight back to listening, so "Hey Atlas"
                        # keeps working while a task runs (barge-in is handled in Core.handle_utterance).
                        fut = asyncio.run_coroutine_threadsafe(self.on_utterance(text, "voice", who), BUS.loop)
                        fut.add_done_callback(_log_handler_result)
                        self._oww.reset()
                    else:
                        BUS.emit({"type": "state", "state": "idle"})
        log.info("microphone released")
        self._oww.reset()
        BUS.emit({"type": "state", "state": "idle"})

    def _ambient_feed(self, pcm16: np.ndarray, rms: float) -> None:
        """Gather a stretch of speech nobody addressed to Atlas and hand it on once it ends. Nothing is stored."""
        now = time.time()
        if rms > self._speech_threshold():
            if not self._amb:
                self._amb_start = now
            self._amb_last = now
            self._amb.append(pcm16.copy())
        elif self._amb and now - self._amb_last < 1.5:
            self._amb.append(pcm16.copy())          # a pause inside a sentence
        elif self._amb:
            self._ambient_flush()
        if self._amb and now - self._amb_start > 30:
            self._ambient_flush()

    def _ambient_flush(self) -> None:
        audio, self._amb = np.concatenate(self._amb).astype(np.float32) / 32768.0, []
        if len(audio) >= 1.5 * RATE:
            self.ambient_sink(audio)

    def _record_utterance(self, stream, preroll=None) -> np.ndarray | None:
        BUS.emit({"type": "state", "state": "listening"})
        frames: list[np.ndarray] = [preroll] if preroll is not None else []
        started = time.time()
        speech_started_at: float | None = None
        last_speech = None
        levels: list[float] = []
        thresh = self._speech_threshold()
        while True:
            if not self._listen.is_set():   # switched off mid-sentence: discard it
                return None
            data, _ = stream.read(BLOCK)
            pcm16 = data[:, 0]
            frames.append(pcm16.copy())
            rms = _rms(pcm16)
            levels.append(rms)
            BUS.emit({"type": "level", "who": "mic", "v": min(1.0, rms * 12)})
            now = time.time()
            if speech_started_at and now - speech_started_at > 8 and looks_like_steady_noise(levels, thresh):
                log.info("recording ended after %.0fs: steady noise, not speech", now - started)
                break
            if rms > thresh:
                if speech_started_at is None:
                    speech_started_at = now
                last_speech = now
            if speech_started_at is None and now - started > self.no_speech_seconds:
                log.info("no speech after wake; giving up after %.0fs (loudest %.4f, needed %.4f)",
                         now - started, max(levels, default=0.0), thresh)
                return None
            if speech_started_at and last_speech and now - last_speech > self.silence_seconds and now - speech_started_at > 0.4:
                break
            if now - started > self.max_seconds:
                break
        audio = np.concatenate(frames).astype(np.float32) / 32768.0
        return audio


def _add_cuda_dlls() -> None:
    """Make the pip-installed CUDA runtime (cuBLAS, cuDNN) visible to CTranslate2 on Windows."""
    import os, sys
    base = os.path.join(sys.prefix, "Lib", "site-packages", "nvidia")
    for sub in ("cublas", "cudnn", "cuda_runtime"):
        d = os.path.join(base, sub, "bin")
        if os.path.isdir(d):
            try:
                os.add_dll_directory(d)
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            except Exception:
                pass


def _identify_speaker(audio):
    try:
        from .integrations import speaker
        who, score = speaker.identify(audio)
        if who:
            log.info("speaker: %s (%.2f)", who, score)
        return who, score
    except Exception:
        log.debug("speaker id failed", exc_info=True)
        return None, 0.0


def _log_handler_result(fut) -> None:
    try:
        fut.result()
    except Exception:
        log.exception("utterance handler failed")


def _rms(pcm16: np.ndarray) -> float:
    x = pcm16.astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(x * x)) + 1e-9)


def _find_input(name: str | None):
    if not name:
        return None
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and name.lower() in d["name"].lower():
            return i
    log.warning("mic %r not found, using default", name)
    return None
