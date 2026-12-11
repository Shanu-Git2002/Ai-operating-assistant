"""
Set up the spoken password lock (core/pass_lock.py). Run it while the assistant
is closed; it only edits config/voice_lock.json (gitignored).

    python tools/password_lock.py set cool      # set the password and turn the lock on
    python tools/password_lock.py enroll        # say the password 5 times: ADDS to your password voiceprint
    python tools/password_lock.py enroll fresh  # same, but throws the earlier samples away
    python tools/password_lock.py enroll-wav F  # same, from a 16 kHz mono WAV recording
    python tools/password_lock.py on | off
    python tools/password_lock.py voice 0.45    # owner-voice match needed with the password
    python tools/password_lock.py voice-check off | on   # off: the password alone unlocks, whoever says it
    python tools/password_lock.py status

The password and the on/off switch are deliberately not changeable by voice:
once unlocked the assistant hears everyone, and anyone could otherwise change it.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import pass_lock as pl              # noqa: E402
from core import voice_lock as vl             # noqa: E402


ENROLL_SECONDS = 25


def _enroll(audio, fresh: bool = False) -> int:
    lock = pl.PasswordLock(vl.LOCK)
    if not lock.cfg["phrase"]:
        print("Set a password first: python tools/password_lock.py set <word>")
        return 1
    print("Checking the recording…")
    found = lock.password_samples(audio)
    need = lock.cfg["print_threshold"]
    for t, text, e in found:
        before = lock.score_against_print(e)
        print(f"  {t:5.1f}s  heard {text!r}" + (
            f"  — with the OLD voiceprint this scores {before:.2f} "
            f"({'would unlock' if before >= need else 'would NOT unlock'}, needs {need:.2f})"
            if before is not None else ""))
    try:
        loo, thr = lock.save_password_print([e for _, _, e in found], keep_old=not fresh)
    except ValueError as e:
        print(f"Not enrolled: {e}. Say the password clearly, with a pause after each one.")
        return 1
    print(f"Password voiceprint saved ({len(loo)} samples in total, {len(found)} new). "
          f"Your own match scores: {', '.join(f'{s:.2f}' for s in loo)}. Unlock needs {thr:.2f}.")
    return 0


def main(argv: list[str]) -> int:
    cfg = vl.load_config()
    pw = {**pl.DEFAULTS, **(cfg.get("password") or {})}
    cmd = argv[0].lower() if argv else "status"
    if cmd == "enroll":
        import numpy as np
        import sounddevice as sd
        print(f"Recording {ENROLL_SECONDS} s. Say the password 5 times, with a 2–3 second pause "
              "after each one, at your normal volume…")
        rec = sd.rec(ENROLL_SECONDS * pl.SAMPLE_RATE, samplerate=pl.SAMPLE_RATE, channels=1, dtype="int16")
        sd.wait()
        return _enroll(rec.reshape(-1).astype(np.float32) / 32768.0,
                       fresh=len(argv) > 1 and argv[1].lower() == "fresh")
    if cmd == "enroll-wav" and len(argv) > 1:
        import wave
        import numpy as np
        with wave.open(argv[1]) as w:
            if w.getframerate() != pl.SAMPLE_RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
                print("The WAV must be 16 kHz, mono, 16-bit.")
                return 1
            raw = w.readframes(w.getnframes())
        if not raw:     # a recording cut off before its header was finalised
            raw = open(argv[1], "rb").read()[44:]
        return _enroll(np.frombuffer(raw[: len(raw) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0)
    if cmd == "set" and len(argv) > 1:
        ok, msg = pl.install(print)
        if not ok:
            print(msg)
            return 1
        phrase = " ".join(argv[1:]).strip()
        try:
            pw.update(phrase=phrase, tokens=pl.tokenize(phrase), enabled=True)
        except ValueError as e:
            print(f"Not set: {e}")
            return 1
        print(f"Password set and lock ON. Spotter tokens: {pw['tokens']}")
    elif cmd in ("on", "off"):
        if cmd == "on" and not (pw["phrase"] and pw["tokens"]):
            print("Set a password first: python tools/password_lock.py set <word>")
            return 1
        pw["enabled"] = cmd == "on"
        print(f"Password lock {cmd.upper()}.")
    elif cmd == "voice-check" and len(argv) > 1 and argv[1].lower() in ("on", "off"):
        pw["voice_check"] = argv[1].lower() == "on"
        print("Voice check ON: the password must be said in the owner's voice." if pw["voice_check"] else
              "Voice check OFF: anyone who says the password unlocks the assistant.")
    elif cmd == "voice" and len(argv) > 1:
        pw["voice_threshold"] = round(min(0.9, max(0.2, float(argv[1]))), 2)
        print(f"Owner-voice match needed with the password: {pw['voice_threshold']:.2f}")
    elif cmd == "status":
        print(f"Password lock: {'ON' if pw['enabled'] else 'OFF'} · password set: {bool(pw['phrase'])} · "
              f"voice check: {'ON' if pw['voice_check'] else 'OFF'} · "
              f"password voiceprint: {pl.PRINT_PATH.exists()} (needs {pw['print_threshold']:.2f}) · "
              f"general voice match needed: {pw['voice_threshold']:.2f} · models installed: {pl.is_installed()} · "
              f"voice enrolled: {vl.VOICEPRINT_PATH.exists()}")
        return 0
    else:
        print(__doc__)
        return 1
    cfg["password"] = pw
    vl.save_config(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
