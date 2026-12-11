"""
RFC 6238 TOTP (SHA-1, 6 digits, 30 s) — what Angel One's login expects.

Implemented with the standard library instead of pulling in pyotp: it is
twenty lines, and it is verified against the RFC's own test vectors.
The secret is never logged; callers pass it straight from the keyring.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time


class TotpError(ValueError):
    pass


def _key(secret_b32: str) -> bytes:
    s = secret_b32.strip().replace(" ", "").upper()
    s += "=" * (-len(s) % 8)
    try:
        key = base64.b32decode(s, casefold=True)
    except Exception:
        raise TotpError("TOTP secret is not valid base32") from None
    if len(key) < 10:
        raise TotpError("TOTP secret is too short")
    return key


def hotp(key: bytes, counter: int, digits: int = 6, digest=hashlib.sha1) -> str:
    mac = hmac.new(key, struct.pack(">Q", counter), digest).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def totp(secret_b32: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    t = time.time() if at is None else at
    return hotp(_key(secret_b32), int(t // step), digits)


def seconds_remaining(at: float | None = None, step: int = 30) -> float:
    t = time.time() if at is None else at
    return step - (t % step)
