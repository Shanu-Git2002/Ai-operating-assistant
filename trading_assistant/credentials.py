"""
Angel One credentials, kept in the OS keyring and nowhere else.

Linux: Secret Service (GNOME Keyring / KWallet). Windows: Credential Manager.
macOS: Keychain. A plaintext or "fail" keyring backend is refused outright, so
a missing system keyring produces an error, never a file on disk.

Session tokens obtained at login (Phase 3) stay in process memory only.
"""
from __future__ import annotations

from dataclasses import dataclass

try:
    import keyring
    from keyring.errors import KeyringError
except ImportError:      # e.g. the assistant's own venv: analysis still works, credentials do not
    keyring = None

    class KeyringError(Exception):
        pass

SERVICE = "jarvis.trading.angelone"
FIELDS = ("api_key", "client_code", "pin", "totp_secret")

# Backends that would either store secrets unencrypted or not store them at all.
_INSECURE_BACKEND_HINTS = ("plaintext", "fail", "null", "uncrypted", "unencrypted")


class CredentialError(RuntimeError):
    pass


class InsecureKeyringError(CredentialError):
    pass


@dataclass(frozen=True)
class AngelOneCredentials:
    api_key: str
    client_code: str
    pin: str
    totp_secret: str

    def __repr__(self) -> str:   # never let a secret reach a log or traceback
        return f"AngelOneCredentials(client_code={mask(self.client_code)}, <redacted>)"

    __str__ = __repr__


def mask(value: str) -> str:
    if not value:
        return "<empty>"
    return "*" * max(0, len(value) - 2) + value[-2:] if len(value) > 4 else "****"


def _backend():
    if keyring is None:
        raise CredentialError("The 'keyring' package is not installed, so credentials can't be stored "
                              "or read. Install it with: pip install keyring")
    kr = keyring.get_keyring()
    name = f"{type(kr).__module__}.{type(kr).__name__}".lower()
    if any(h in name for h in _INSECURE_BACKEND_HINTS):
        raise InsecureKeyringError(
            f"The keyring backend '{type(kr).__name__}' is not a secure store. "
            "Install/unlock the system keyring (GNOME Keyring, KWallet, Windows "
            "Credential Manager or macOS Keychain) and try again.")
    return kr


def store_credentials(**values: str) -> None:
    unknown = set(values) - set(FIELDS)
    if unknown:
        raise CredentialError(f"Unknown credential field(s): {', '.join(sorted(unknown))}")
    kr = _backend()
    try:
        for k, v in values.items():
            v = (v or "").strip()
            if not v:
                raise CredentialError(f"{k} is empty")
            kr.set_password(SERVICE, k, v)
    except KeyringError as e:
        raise CredentialError(f"Keyring write failed: {type(e).__name__}") from None


def load_credentials() -> AngelOneCredentials:
    kr = _backend()
    try:
        vals = {k: kr.get_password(SERVICE, k) for k in FIELDS}
    except KeyringError as e:
        raise CredentialError(f"Keyring read failed: {type(e).__name__}") from None
    missing = [k for k, v in vals.items() if not v]
    if missing:
        raise CredentialError(f"Missing Angel One credential(s): {', '.join(missing)}")
    return AngelOneCredentials(**vals)


def credentials_status() -> dict[str, bool]:
    """Which fields are set — booleans only, safe to show in a UI."""
    kr = _backend()
    out = {}
    for k in FIELDS:
        try:
            out[k] = bool(kr.get_password(SERVICE, k))
        except KeyringError:
            out[k] = False
    return out


def clear_credentials() -> None:
    kr = _backend()
    for k in FIELDS:
        try:
            kr.delete_password(SERVICE, k)
        except Exception:
            pass


# Keys that must never appear verbatim in the audit log or risk events.
_SENSITIVE_KEYS = ("password", "pin", "totp", "secret", "api_key", "apikey",
                   "token", "jwt", "authorization", "refresh")


def redact(obj):
    """Deep-copy a JSON-ish structure with sensitive values replaced."""
    if isinstance(obj, dict):
        return {k: ("<redacted>" if any(s in str(k).lower() for s in _SENSITIVE_KEYS)
                    else redact(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    return obj
