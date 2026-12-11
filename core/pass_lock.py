"""
Password Lock — the assistant starts LOCKED and opens only when the owner says
the passphrase in their own voice.

While locked, nothing the microphone hears reaches the Live session (main.py
sends silence instead, exactly like a voice rejected by voice_lock), and typed,
phone and dashboard input is refused. Everything is checked on this machine:

  1. The mic stream is split into utterances (energy VAD).
  2. Each utterance is checked for the passphrase two ways, and either is
     enough: an offline keyword spotter (sherpa-onnx KWS, ~20 MB) that runs on
     the live stream, and an offline Whisper tiny.en transcription (~40 MB) of
     the finished utterance. The tiny spotter alone missed most real attempts.
  3. That utterance — only that utterance — is compared with the owner's
     PASSWORD voiceprint: the owner saying the passphrase itself, enrolled with
     tools/password_lock.py enroll (password.print_threshold). A single word
     scores poorly against the general voiceprint (built from ~20 s of free
     speech), but very well against the same word — measured 0.82–0.92 for the
     owner versus 0.47–0.55 on the general print. Without a password
     voiceprint, the general one is used (password.voice_threshold).

Both the phrase and the voice must pass. Once unlocked, the session hears
everyone (voice_lock is bypassed) until the app restarts or someone says "lock".

Models are downloaded once into ~/.jarvis_models. Settings live in
config/voice_lock.json under "password" (gitignored). Both checks have to know
the phrase, so it is stored there as text: it is a spoken word that anyone
nearby can hear, not a cryptographic secret. The phrase and on/off switch can be
changed only with tools/password_lock.py, never by voice.
"""
from __future__ import annotations

import collections
import os
import queue
import re
import tarfile
import threading
import time
import urllib.request
import wave
from typing import Callable, Optional

import numpy as np

from core import voice_lock as vl

_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
KWS_NAME = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
KWS_DIR = vl.MODELS_DIR / KWS_NAME
_KWS_FILES = {"tokens": "tokens.txt",
              "encoder": "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
              "decoder": "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
              "joiner": "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"}
KEYWORDS_FILE = KWS_DIR / "assistant_password.txt"
ASR_NAME = "sherpa-onnx-whisper-tiny.en"
ASR_DIR = vl.MODELS_DIR / ASR_NAME
_ASR_FILES = {"encoder": "tiny.en-encoder.int8.onnx", "decoder": "tiny.en-decoder.int8.onnx",
              "tokens": "tiny.en-tokens.txt"}
# (name, release folder, files that must exist, approx download size)
_MODELS = ((KWS_NAME, "kws-models", _KWS_FILES, "17 MB"), (ASR_NAME, "asr-models", _ASR_FILES, "113 MB"))

# Troubleshooting only: PASSLOCK_DEBUG_WAV=/path/file.wav records what the lock
# hears (up to DEBUG_MAX_SECS) and prints each utterance's transcript and score.
DEBUG_WAV = os.environ.get("PASSLOCK_DEBUG_WAV", "").strip()
DEBUG_MAX_SECS = 900

PRINT_PATH = vl.BASE_DIR / "memory" / "voiceprint_password.npy"   # gitignored (voiceprint*.npy)
# Every enrolled sample's embedding, so each enrollment ADDS to the print instead
# of replacing it: a print from one day's samples can miss the owner on another day.
SAMPLES_PATH = vl.BASE_DIR / "memory" / "voiceprint_password_samples.npy"
MIN_ENROLL_SAMPLES = 3

SAMPLE_RATE = vl.SAMPLE_RATE
MIN_SPEECH_SECS = 0.4         # shorter than this, the whole utterance is scored
PRE_ROLL_BLOCKS = 5            # ~0.3 s of audio kept before speech starts
END_SILENCE_SECS = 0.6         # silence that ends an utterance
MAX_UTTERANCE_SECS = 4.0
MIN_UTTERANCE_SECS = 0.2

# Wrong-password alerts. A locked assistant hears everything in the room, so
# only a short, isolated utterance counts as a password attempt; chatter does not.
ATTEMPT_MAX_WORDS = 3
ATTEMPT_MAX_SECS = 2.5
BURST_WINDOW_SECS = 300        # this many failures within this window → burst alert
BURST_COUNT = 3
# The assistant's own lines, in case its voice leaks back through the speakers.
_OWN_LINES = ("wrong password", "not my owner", "say the password", "too many wrong", "i'm locked",
              "password accepted")

DEFAULTS = {
    "enabled": False,
    "phrase": "",
    "tokens": "",              # the phrase in the spotter's BPE tokens
    "voice_check": True,       # False: the password alone unlocks, whoever says it
    "voice_threshold": 0.50,   # owner similarity needed vs the general voiceprint (fallback)
    "print_threshold": 0.75,   # similarity needed vs the password voiceprint (set at enrollment)
    "keyword_threshold": 0.25,  # spotter trigger threshold (lower = triggers more easily)
    "keyword_boost": 1.5,
}


# ── Models ───────────────────────────────────────────────────────────────────

def is_installed() -> bool:
    return all((vl.MODELS_DIR / name / f).exists() for name, _, files, _ in _MODELS for f in files.values())


def install(logger: Callable[[str], None] = print) -> tuple[bool, str]:
    """Downloads and unpacks the keyword-spotting and Whisper tiny.en models if missing."""
    vl.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for name, folder, files, size in _MODELS:
        if all((vl.MODELS_DIR / name / f).exists() for f in files.values()):
            continue
        logger(f"SYS: Downloading a password-lock model ({size})…")
        tmp = vl.MODELS_DIR / (name + ".tar.bz2.part")
        try:
            urllib.request.urlretrieve(f"{_RELEASES}{folder}/{name}.tar.bz2", tmp)
            with tarfile.open(tmp) as t:
                t.extractall(vl.MODELS_DIR, filter="data")   # refuses paths outside MODELS_DIR
        except Exception as e:
            return False, f"Password-lock model download failed: {e}"
        finally:
            tmp.unlink(missing_ok=True)
        if name == ASR_NAME:                                 # only the int8 files are used
            for p in (vl.MODELS_DIR / name).glob("*.onnx"):
                if p.name not in files.values():
                    p.unlink(missing_ok=True)
    return (True, "Password lock models installed.") if is_installed() else (
        False, "Password-lock models are incomplete after download.")


def tokenize(phrase: str) -> str:
    """The phrase in the spotter's tokens. Uses the model's own SentencePiece
    model when the package is available, otherwise a longest-match spelling
    (close, but not always identical to SentencePiece)."""
    words = phrase.upper().split()
    if not words:
        raise ValueError("the password is empty")
    try:
        import sentencepiece as spm
        sp = spm.SentencePieceProcessor(model_file=str(KWS_DIR / "bpe.model"))
        return " ".join(sp.encode(" ".join(words), out_type=str))
    except ImportError:
        pass
    vocab = {ln.split()[0] for ln in (KWS_DIR / "tokens.txt").read_text(encoding="utf-8").splitlines()
             if ln.strip()}
    out = []
    for w in words:
        s, i = "▁" + w, 0
        while i < len(s):
            for j in range(len(s), i, -1):
                if s[i:j] in vocab:
                    out.append(s[i:j])
                    i = j
                    break
            else:
                raise ValueError(f"'{w}' cannot be spelled with the keyword model's tokens")
    return " ".join(out)


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]", " ", (text or "").lower()).split()


def says_phrase(transcript: str, phrase: str) -> bool:
    """True when the phrase's words appear, in order and together, in the transcript."""
    t, p = _words(transcript), _words(phrase)
    return bool(p) and any(t[i:i + len(p)] == p for i in range(len(t) - len(p) + 1))


def looks_like_attempt(transcript: str, seconds: float) -> bool:
    """A short, isolated utterance that is plausibly someone trying a password."""
    t = (transcript or "").strip()
    if not t or t[0] in "([*♪" or seconds > ATTEMPT_MAX_SECS:
        return False                     # silence, Whisper noise tags ("(wind blowing)"), long talk
    low = " ".join(_words(t))
    if any(line in low for line in _OWN_LINES):
        return False
    return 1 <= len(_words(t)) <= ATTEMPT_MAX_WORDS


def _speech_only(pcm: np.ndarray) -> np.ndarray:
    """Drops the quiet 20 ms frames so the voice check scores the speech."""
    n = 320
    frames = pcm[: len(pcm) // n * n].reshape(-1, n)
    if not len(frames):
        return pcm
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    keep = frames[rms >= max(0.1 * float(rms.max()), 0.003)]
    return keep.ravel() if len(keep) * n >= MIN_SPEECH_SECS * SAMPLE_RATE else pcm


class _Segmenter:
    """Energy VAD over mic blocks: returns a finished utterance (float32) or None."""

    def __init__(self):
        self.noise = 0.01
        self.pre: collections.deque = collections.deque(maxlen=PRE_ROLL_BLOCKS)
        self.blocks: list[np.ndarray] = []
        self.silent = 0.0
        self.speech = 0.0

    def reset(self) -> None:
        self.pre.clear()
        self.blocks, self.silent, self.speech = [], 0.0, 0.0

    def push(self, f: np.ndarray) -> Optional[np.ndarray]:
        rms = float(np.sqrt(np.mean(f ** 2))) if len(f) else 0.0
        secs = len(f) / SAMPLE_RATE
        loud = rms > max(self.noise * 3.0, 0.008)
        if not self.blocks:
            if not loud:
                self.noise = max(0.002, 0.97 * self.noise + 0.03 * rms)
                self.pre.append(f)
                return None
            self.blocks = list(self.pre)
            self.pre.clear()
        self.blocks.append(f)
        if loud:
            self.speech += secs
            self.silent = 0.0
        else:
            self.silent += secs
        total = sum(len(b) for b in self.blocks) / SAMPLE_RATE
        if self.silent >= END_SILENCE_SECS or total >= MAX_UTTERANCE_SECS:
            utt, enough = np.concatenate(self.blocks), self.speech >= MIN_UTTERANCE_SECS
            self.reset()
            return utt if enough else None
        return None


def build_password_print(embeddings: list[np.ndarray]) -> tuple[np.ndarray, list[float], float]:
    """Centroid of the owner's passphrase samples, each sample's leave-one-out
    score, and a threshold set just under the owner's own lowest score."""
    if len(embeddings) < MIN_ENROLL_SAMPLES:
        raise ValueError(f"need at least {MIN_ENROLL_SAMPLES} samples of the password, got {len(embeddings)}")
    E = np.stack(embeddings)
    loo = []
    for k in range(len(E)):
        c = np.delete(E, k, axis=0).mean(axis=0)
        loo.append(float(E[k] @ (c / (np.linalg.norm(c) + 1e-9))))
    c = E.mean(axis=0)
    thr = float(np.clip(min(loo) - 0.07, 0.65, 0.85))
    return (c / (np.linalg.norm(c) + 1e-9)).astype(np.float32), loo, round(thr, 2)


# ── The lock ─────────────────────────────────────────────────────────────────

class PasswordLock:
    def __init__(self, voice: vl.VoiceLock):
        self.voice = voice
        self.locked = self.enabled            # comes up locked whenever it is on
        self._q: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=400)    # ~25 s of mic blocks
        self._reset = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._kws = None
        self._stream = None
        self._asr = None
        self.failed: Optional[str] = None
        self.last_score: Optional[float] = None
        self._print: Optional[np.ndarray] = None
        if PRINT_PATH.exists():
            try:
                self._print = np.load(PRINT_PATH)
            except Exception as e:
                print(f"[PassLock] Could not read the password voiceprint: {e}")

        # wrong-password attempts: all since the last lock, and recent ones for bursts
        self.attempts_since_lock = 0
        self._recent: collections.deque = collections.deque()

        # hooks set by main.py
        self.on_unlock: Callable[[Optional[float]], None] = lambda score: None
        # on_alert(kind, heard, score, recent_count): kind is "wrong_word" or "wrong_voice"
        self.on_alert: Callable[[str, str, Optional[float], int], None] = lambda *a: None
        self.log: Callable[[str], None] = print

    # ── state ───────────────────────────────────────────────────────────────
    @property
    def cfg(self) -> dict:
        return {**DEFAULTS, **(self.voice.cfg.get("password") or {})}

    @property
    def enabled(self) -> bool:
        c = self.cfg
        return bool(c["enabled"] and c["phrase"].strip() and c["tokens"].strip())

    @property
    def bypass_voice_lock(self) -> bool:
        """Unlocked with the password: everyone is heard for this session."""
        return self.enabled and not self.locked

    def status(self) -> str:
        if not self.enabled:
            return "Password lock is off."
        if self.failed:
            return f"Password lock is on but not working: {self.failed}"
        return ("Password lock is on and LOCKED — waiting for the owner's password."
                if self.locked else "Password lock is on and unlocked for this session.")

    def lock(self) -> str:
        if not self.enabled:
            return "Password lock is off, so there is nothing to lock."
        self._reset.set()
        self.attempts_since_lock = 0
        self._recent.clear()
        self.locked = True
        self.start()
        self.log("SYS: 🔒 Locked. Say the password to unlock.")
        return "Locked. I will not listen to anyone until the owner says the password."

    def start(self) -> None:
        if self.enabled and not (self._worker and self._worker.is_alive()):
            self._worker = threading.Thread(target=self._run, daemon=True, name="PasswordLock")
            self._worker.start()

    # ── audio thread ────────────────────────────────────────────────────────
    def feed(self, frame: np.ndarray) -> None:
        """Called from the mic callback while locked. Cheap and never blocks."""
        if not self.locked:
            return
        try:
            self._q.put_nowait(np.asarray(frame, dtype=np.int16).reshape(-1).copy())
        except queue.Full:
            pass

    # ── worker thread ───────────────────────────────────────────────────────
    def _build(self) -> None:
        ok, msg = install(self.log)
        if not ok:
            raise RuntimeError(msg)
        import sherpa_onnx as so
        c = self.cfg
        KEYWORDS_FILE.write_text(f"{c['tokens']} :{c['keyword_boost']} #{c['keyword_threshold']}\n",
                                 encoding="utf-8")
        k = {n: str(KWS_DIR / v) for n, v in _KWS_FILES.items()}
        self._kws = so.KeywordSpotter(tokens=k["tokens"], encoder=k["encoder"], decoder=k["decoder"],
                                      joiner=k["joiner"], keywords_file=str(KEYWORDS_FILE),
                                      num_threads=1, max_active_paths=4, provider="cpu")
        self._stream = self._kws.create_stream()
        a = {n: str(ASR_DIR / v) for n, v in _ASR_FILES.items()}
        self._asr = so.OfflineRecognizer.from_whisper(encoder=a["encoder"], decoder=a["decoder"],
                                                      tokens=a["tokens"], language="en",
                                                      task="transcribe", num_threads=2)

    def password_samples(self, audio: np.ndarray) -> list[tuple[float, str, np.ndarray]]:
        """For enrollment: (start second, transcript, speaker embedding) of every
        utterance in `audio` (float32, 16 kHz) whose transcript says the phrase."""
        if self._asr is None:
            self._build()
        seg, out, block = _Segmenter(), [], 1024
        for i in range(0, len(audio), block):
            utt = seg.push(audio[i:i + block])
            if utt is None:
                continue
            text = self._transcribe(utt)
            if says_phrase(text, self.cfg["phrase"]):
                out.append((round(i / SAMPLE_RATE, 1), text, self.voice.embed_clip(_speech_only(utt))))
        return out

    def score_against_print(self, embedding: np.ndarray) -> Optional[float]:
        return None if self._print is None else float(self._print @ embedding)

    def save_password_print(self, embeddings: list[np.ndarray], keep_old: bool = True) -> tuple[list[float], float]:
        """Builds the password print from these samples plus (keep_old) every
        earlier sample. A print saved before samples were kept counts as one."""
        old: list[np.ndarray] = []
        if keep_old:
            if SAMPLES_PATH.exists():
                old = list(np.load(SAMPLES_PATH))
            elif self._print is not None:
                old = [self._print]
        if len(embeddings) < MIN_ENROLL_SAMPLES:
            raise ValueError(f"need at least {MIN_ENROLL_SAMPLES} samples of the password, got {len(embeddings)}")
        allx = old + list(embeddings)
        centroid, loo, thr = build_password_print(allx)
        PRINT_PATH.parent.mkdir(parents=True, exist_ok=True)
        np.save(SAMPLES_PATH, np.stack(allx).astype(np.float32))
        np.save(PRINT_PATH, centroid)
        self._print = centroid
        pw = {**DEFAULTS, **(self.voice.cfg.get("password") or {}), "print_threshold": thr}
        self.voice.cfg["password"] = pw
        vl.save_config(self.voice.cfg)
        return loo, thr

    def _transcribe(self, utt: np.ndarray) -> str:
        s = self._asr.create_stream()
        s.accept_waveform(SAMPLE_RATE, utt)
        self._asr.decode_stream(s)
        return s.result.text.strip()

    def _run(self) -> None:
        try:
            self._build()
            self.failed = None
        except Exception as e:
            self.failed = str(e)
            self.log(f"ERR: Password lock could not start ({e}). Assistant stays locked; "
                     "turn it off with: python tools/password_lock.py off")
            return
        dbg = wave.open(DEBUG_WAV, "wb") if DEBUG_WAV else None
        if dbg:
            dbg.setnchannels(1)
            dbg.setsampwidth(2)
            dbg.setframerate(SAMPLE_RATE)
            print(f"[PassLock] debug: recording what the lock hears to {DEBUG_WAV}")
        dbg_samples = 0
        seg, kws_hit = _Segmenter(), False
        while True:
            pcm = self._q.get()
            if self._reset.is_set():
                self._reset.clear()
                seg.reset()
                kws_hit = False
            if not self.locked:
                continue
            if dbg and dbg_samples < DEBUG_MAX_SECS * SAMPLE_RATE:
                dbg.writeframes(pcm.tobytes())
                dbg_samples += len(pcm)
                if dbg_samples >= DEBUG_MAX_SECS * SAMPLE_RATE:
                    dbg.close()
            f = pcm.astype(np.float32) / 32768.0
            self._stream.accept_waveform(SAMPLE_RATE, f)
            while self._kws.is_ready(self._stream):
                self._kws.decode_stream(self._stream)
            if self._kws.get_result(self._stream):
                self._kws.reset_stream(self._stream)
                kws_hit = True
            utt = seg.push(f)
            if utt is not None:
                hit, kws_hit = kws_hit, False
                try:
                    self._check(utt, hit)
                except Exception as e:
                    self.log(f"ERR: Password check failed ({e}). Still locked.")

    def _check(self, utt: np.ndarray, kws_hit: bool) -> None:
        text = self._transcribe(utt)
        heard = kws_hit or says_phrase(text, self.cfg["phrase"])
        if DEBUG_WAV:
            print(f"[PassLock] debug: utterance {len(utt) / SAMPLE_RATE:.1f}s, spotter "
                  f"{'HIT' if kws_hit else '-'}, transcript {text!r} → {'password' if heard else 'no'}")
        if not heard:
            if looks_like_attempt(text, len(utt) / SAMPLE_RATE):
                self._failed_attempt("wrong_word", text, None)
            return
        if not self.cfg["voice_check"]:
            thr, ok, owner = 0.0, True, None
            self.log("SYS: Password heard (voice check is off, so the password alone unlocks).")
        elif self._print is not None:
            thr = float(self.cfg["print_threshold"])
            owner = float(self._print @ self.voice.embed_clip(_speech_only(utt)))
            ok = owner >= thr
        elif self.voice.enrolled:
            thr = float(self.cfg["voice_threshold"])
            owner, other = self.voice.score_clip(_speech_only(utt))
            ok = owner >= thr and other - owner < vl.OTHER_MARGIN
        else:
            thr, ok, owner = 0.0, True, None
            self.log("SYS: Password heard. No voice is enrolled, so the password alone unlocks.")
        self.last_score = owner
        print(f"[PassLock] password heard ({'spotter' if kws_hit else 'transcript'}), "
              f"{'no voice check' if not self.cfg['voice_check'] else 'password' if self._print is not None else 'general'} voiceprint match "
              f"{owner if owner is None else round(owner, 2)} (needs {thr:.2f}) → "
              f"{'UNLOCK' if ok else 'stay locked'}")
        if ok:
            self.locked = False
            self._reset.set()
            self.log("SYS: 🔓 Password accepted" + (f" (voice match {owner:.2f})." if owner is not None else "."))
            self.on_unlock(owner)
        else:
            self._failed_attempt("wrong_voice", text, owner)

    def _failed_attempt(self, kind: str, heard: str, score: Optional[float]) -> None:
        now = time.monotonic()
        self.attempts_since_lock += 1
        self._recent.append(now)
        while self._recent and now - self._recent[0] > BURST_WINDOW_SECS:
            self._recent.popleft()
        print(f"[PassLock] ALERT {kind}: heard {heard!r}"
              + (f", voice match {score:.2f}" if score is not None else "")
              + f" · {len(self._recent)} failed in the last {BURST_WINDOW_SECS // 60} min")
        try:
            self.on_alert(kind, heard, score, len(self._recent))
        except Exception as e:
            print(f"[PassLock] alert hook failed: {e}")


LOCK = PasswordLock(vl.LOCK)
