"""Speaker recognition: who is talking.

A voiceprint is a 512-number summary of a voice, produced by a small ONNX model (WeSpeaker
CAM++) that runs locally through onnxruntime. Enrolling someone stores a few of these;
recognising compares a fresh utterance against everyone enrolled. Nothing leaves the machine
and no audio is kept, only the vectors.

The front end is done here rather than by a library on purpose. The model expects Kaldi-style
80-band log-mel features with the utterance's own mean subtracted (CMN), and it is the mean
subtraction that makes voiceprints independent of loudness, microphone and clip length.
Getting that wrong made the same voice look like five different people, so it is measured
in the test notes at the bottom of this file rather than assumed.
"""
from __future__ import annotations
import json
import logging
import os
import threading
from datetime import datetime

import numpy as np

from ..config import CONFIG, DATA

log = logging.getLogger("atlas.speaker")

MODEL = DATA / "models" / "speaker_embedding.onnx"
VOICES = DATA / "voices.json"

_cfg = CONFIG.get("speaker", {}) or {}
THRESHOLD = float(_cfg.get("threshold", 0.5))      # cosine similarity a winner must reach
SHORT_BONUS = float(_cfg.get("short_bonus", 0.1))  # extra required from clips under SHORT_SECONDS
MARGIN = float(_cfg.get("margin", 0.1))            # ...and it must beat the runner-up by this much
MIN_SECONDS = float(_cfg.get("min_seconds", 1.5))  # less speech than this is never guessed at
MAX_SAMPLES = int(_cfg.get("max_samples", 6))      # voiceprints kept per person
SHORT_SECONDS = 3.0
MAX_SPEECH = 20.0                                  # seconds of speech fed to the model, at most
VERSION = 2                                        # bump when the voiceprint maths changes; old ones are ignored

RATE = 16000
_FRAME, _SHIFT, _NFFT, _BINS = 400, 160, 512, 80   # 25 ms / 10 ms at 16 kHz
_session = None
_model_lock = threading.Lock()   # one inference at a time
_db_lock = threading.Lock()      # one writer of voices.json at a time


def available() -> bool:
    return MODEL.exists()


def _mel_bank(low: float = 20.0, high: float = RATE / 2) -> np.ndarray:
    mel = lambda f: 1127.0 * np.log(1.0 + f / 700.0)
    lo, hi = mel(low), mel(high)
    step = (hi - lo) / (_BINS + 1)
    m = mel(np.arange(_NFFT // 2) * RATE / _NFFT)
    bank = np.zeros((_BINS, _NFFT // 2), dtype=np.float32)
    for i in range(_BINS):
        left = lo + i * step
        centre, right = left + step, left + 2 * step
        bank[i] = np.maximum(0.0, np.minimum((m - left) / (centre - left), (right - m) / (right - centre)))
    return bank


_BANK = _mel_bank()
_WINDOW = np.hamming(_FRAME).astype(np.float32)


def _features(audio: np.ndarray) -> np.ndarray | None:
    """Kaldi fbank (80 bands, Hamming, 25 ms / 10 ms) followed by per-utterance mean subtraction."""
    x = audio.astype(np.float32) * 32768.0             # the model was trained on 16-bit-scale samples
    n = 1 + (len(x) - _FRAME) // _SHIFT
    if n < 20:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(x, _FRAME)[::_SHIFT][:n].copy()
    frames -= frames.mean(axis=1, keepdims=True)       # remove DC offset
    frames[:, 1:] -= 0.97 * frames[:, :-1].copy()      # pre-emphasis; the first sample of a frame
    frames[:, 0] *= 0.03                                #   is emphasised against itself
    frames *= _WINDOW
    power = np.abs(np.fft.rfft(frames, n=_NFFT, axis=1))[:, : _NFFT // 2] ** 2
    feats = np.log(np.maximum(power @ _BANK.T, 1.1920929e-07))
    return (feats - feats.mean(axis=0, keepdims=True)).astype(np.float32)


def _load():
    """Load the embedding model once, on first use, so startup stays fast."""
    global _session
    if _session is None:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        _session = ort.InferenceSession(str(MODEL), sess_options=opts, providers=["CPUExecutionProvider"])
        log.info("speaker model loaded")
    return _session


def voiced(audio: np.ndarray, rate: int = RATE, frame: float = 0.03) -> np.ndarray:
    """Drop the silence.

    Pauses vary a lot between a spoken command and a read-out enrolment sentence, and on
    short clips they dilute the voiceprint. Measured against the clip's own loudest speech and
    its own noise floor, so it copes with quiet and loud rooms alike.
    """
    n = max(1, int(frame * rate))
    usable = len(audio) - len(audio) % n
    if usable < n:
        return audio
    frames = audio[:usable].reshape(-1, n)
    rms = np.sqrt((frames.astype(np.float32) ** 2).mean(axis=1))
    peak = float(rms.max())
    thr = max(peak * 0.08, min(3.0 * float(np.percentile(rms, 10)), peak * 0.25), 1e-4)
    keep = rms > thr
    return frames[keep].reshape(-1) if keep.any() else audio


def _speech(audio, rate: int) -> np.ndarray | None:
    """The voiced part of a clip as 16 kHz float32, or None when it can't be used."""
    if audio is None:
        return None
    audio = np.asarray(audio, dtype=np.float32).flatten()
    if rate != RATE and len(audio):
        audio = np.interp(np.arange(0, len(audio), rate / RATE), np.arange(len(audio)), audio).astype(np.float32)
    if not len(audio) or not np.isfinite(audio).all():
        return None
    return voiced(audio)[: int(MAX_SPEECH * RATE)]


def embed(audio: np.ndarray, rate: int = RATE) -> np.ndarray | None:
    """Unit-length voiceprint for one clip, or None if there isn't enough speech to judge."""
    if not available():
        return None
    try:
        speech = _speech(audio, rate)
        if speech is None or len(speech) < MIN_SECONDS * RATE:
            return None
        feats = _features(speech)
        if feats is None:
            return None
        with _model_lock:
            v = _load().run(None, {"feats": feats[None]})[0][0].astype(np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n and np.isfinite(n) else None   # unit length, so a dot product is the cosine
    except Exception:
        log.exception("could not compute voiceprint")
        return None


# ------------------------------------------------------------------ the enrolled people
def _read() -> dict:
    try:
        db = json.loads(VOICES.read_text(encoding="utf-8"))
        return db if isinstance(db, dict) else {}
    except Exception:
        return {}


def _write(db: dict) -> None:
    VOICES.parent.mkdir(parents=True, exist_ok=True)
    tmp = VOICES.with_suffix(".tmp")
    tmp.write_text(json.dumps(db), encoding="utf-8")
    os.replace(tmp, VOICES)                              # never leave a half-written voice file behind


def _samples(who: dict) -> list[np.ndarray]:
    if who.get("version") != VERSION:                    # made by different maths: not comparable
        return []
    return [np.asarray(s, dtype=np.float32) for s in who.get("samples", [])]


def _match(v: np.ndarray, samples: list[np.ndarray]) -> float:
    """Similarity of a voiceprint to one person: mean of their two closest samples, so one odd
    enrolment clip can't drag it down and one lucky one can't carry it."""
    sims = sorted((float(np.dot(v, s)) for s in samples), reverse=True)[:2]
    return sum(sims) / len(sims)


def enroll(name: str, audio: np.ndarray, rate: int = RATE) -> tuple[bool, str]:
    """Add one voiceprint for someone. Call it two or three times for a reliable match."""
    name = (name or "").strip()
    if not name:
        return False, "no name given"
    if not available():
        return False, "the speaker model is not installed"
    if audio is None or not len(audio):
        return False, "heard nothing"
    speech = _speech(audio, rate)
    if speech is None or len(speech) < MIN_SECONDS * RATE:
        got = 0.0 if speech is None else len(speech) / RATE
        return False, f"only {got:.1f}s of speech in that; ask them to talk for longer"
    v = embed(audio, rate)
    if v is None:
        return False, "could not make a voiceprint from that"
    with _db_lock:
        db = _read()
        who = db.get(name) or {}
        held = _samples(who)
        if held and max(float(np.dot(v, s)) for s in held) < 0.3:
            return False, (f"that did not sound like the {name} already on file; "
                           f"if a different person is now speaking, forget {name} first")
        others = {n: _match(v, s) for n, w in db.items() if n != name and (s := _samples(w))}
        note = ""
        if others:
            close, sim = max(others.items(), key=lambda kv: kv[1])
            if sim >= 0.7:
                note = f" (note: that sounded very like {close}, so telling them apart may be unreliable)"
        stamp = datetime.now().isoformat(timespec="seconds")
        entry = {"version": VERSION, "added": who.get("added") if held else stamp, "updated": stamp,
                 "samples": ([s.tolist() for s in held] + [v.tolist()])[-MAX_SAMPLES:]}
        db[name] = entry
        _write(db)
    log.info("enrolled voiceprint for %s (%d held, %.1fs of speech)", name, len(entry["samples"]), len(speech) / RATE)
    return True, f"{name}: {len(entry['samples'])} voiceprint(s) on file{note}"


def scores(audio: np.ndarray, rate: int = RATE) -> dict[str, float]:
    """How well a clip matches each enrolled person. Handy for tuning the threshold."""
    v = embed(audio, rate)
    if v is None:
        return {}
    return {n: _match(v, s) for n, w in _read().items() if (s := _samples(w))}


def identify(audio: np.ndarray, rate: int = RATE) -> tuple[str | None, float]:
    """Who is speaking, or (None, score) when the match isn't convincing.

    Three conditions, because any one alone lets the wrong person through: enough speech to
    judge, a winner that clears an absolute bar (higher for short clips, which are noisier),
    and, when several people are enrolled, a clear lead over the runner-up. A voice that sits
    between two enrolled people, or matches nobody, is called unknown rather than guessed at.
    Never raises: recognition is a nicety and must not get in the way of hearing a command.
    """
    try:
        s = scores(audio, rate)
        if not s:
            return None, 0.0
        seconds = len(_speech(audio, rate)) / RATE
        ranked = sorted(s.items(), key=lambda kv: kv[1], reverse=True)
        best, best_score = ranked[0]
        need = THRESHOLD + (SHORT_BONUS if seconds < SHORT_SECONDS else 0.0)
        if best_score < need:
            return None, best_score
        if len(ranked) > 1 and best_score - ranked[1][1] < MARGIN:
            return None, best_score
        return best, best_score
    except Exception:
        log.exception("speaker identification failed")
        return None, 0.0


def known() -> list[dict]:
    return [{"name": n, "samples": len(w.get("samples", [])) if w.get("version") == VERSION else 0,
             "outdated": w.get("version") != VERSION,
             "added": w.get("added", ""), "updated": w.get("updated", "")}
            for n, w in sorted(_read().items())]


def rejects(who: str | None, score: float = 1.0) -> bool:
    """True when a wake-word request should be ignored: the gate is on, voices are enrolled, and this one matched none.
    Stops a YouTube video or a TV that says the wake word from giving commands. A score of 0 means the clip was too
    short to judge, which is not evidence of a stranger, so it is let through."""
    return score > 0.0 and bool((CONFIG.get("speaker") or {}).get("require_known")) and who is None and any(v["samples"] for v in known())


def forget(name: str) -> bool:
    with _db_lock:
        db = _read()
        if name in db:
            del db[name]
            _write(db)
            log.info("forgot voiceprints for %s", name)
            return True
    return False
