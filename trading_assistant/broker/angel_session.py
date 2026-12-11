"""
Angel One login + session lifecycle.

  * Credentials are read from the OS keyring at login time and then dropped:
    only the API key and client code stay in memory between logins, the PIN
    and TOTP secret do not.
  * Tokens live in this object only — never on disk, never in a log, never in
    a repr. Angel One expires them at 00:00 IST every day, so the session is
    renewed before midnight and a fresh login is forced after it.
  * A rejected token is refreshed once (generateTokens), then a full login is
    tried once. Two failed logins in a row lock the session until a human
    resets it, so a wrong PIN can never hammer the broker into locking the
    account.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

from .. import credentials as cred
from ..session import IST, now_ist
from .angel_http import AngelApiError, AngelHttp, TokenError
from .base import BrokerError
from .totp import seconds_remaining, totp


class LoginLocked(BrokerError):
    pass


class _Tokens:
    __slots__ = ("jwt", "refresh", "feed", "issued_at", "expires_at")

    def __init__(self, jwt: str, refresh: str, feed: str, issued_at: datetime, expires_at: datetime):
        self.jwt, self.refresh, self.feed = jwt, refresh, feed
        self.issued_at, self.expires_at = issued_at, expires_at

    def __repr__(self) -> str:
        return f"<tokens issued={self.issued_at:%H:%M:%S} expires={self.expires_at:%Y-%m-%d %H:%M}>"


@dataclass(frozen=True)
class FeedCredentials:
    jwt: str
    api_key: str
    client_code: str
    feed_token: str

    def __repr__(self) -> str:
        return f"FeedCredentials(client_code={cred.mask(self.client_code)}, <redacted>)"

    __str__ = __repr__


def _next_midnight(now: datetime) -> datetime:
    n = now.astimezone(IST)
    return datetime(n.year, n.month, n.day, tzinfo=IST) + timedelta(days=1)


class AngelSession:
    def __init__(self, http: AngelHttp, *,
                 load_credentials: Callable[[], cred.AngelOneCredentials] = cred.load_credentials,
                 clock: Callable[[], datetime] = now_ist,
                 wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 renew_before: timedelta = timedelta(minutes=5),
                 max_login_failures: int = 2):
        self._http = http
        self._load = load_credentials
        self._clock, self._wall, self._sleep = clock, wall, sleep
        self._renew_before = renew_before
        self._max_failures = max_login_failures
        self._lock = threading.RLock()
        self._tokens: Optional[_Tokens] = None
        self._api_key: Optional[str] = None
        self._client_code: Optional[str] = None
        self._failures = 0
        self._last_totp_window: Optional[int] = None
        self.last_error: Optional[str] = None

    def __repr__(self) -> str:
        return f"AngelSession(logged_in={self.logged_in}, failures={self._failures})"

    # ── state ────────────────────────────────────────────────────────────
    @property
    def logged_in(self) -> bool:
        t = self._tokens
        return t is not None and self._clock() < t.expires_at

    def status(self) -> dict:
        t = self._tokens
        return {"logged_in": self.logged_in,
                "client_code": cred.mask(self._client_code or ""),
                "expires_at": t.expires_at.isoformat() if t else None,
                "login_failures": self._failures,
                "locked": self._failures >= self._max_failures,
                "last_error": self.last_error}

    def reset_lock(self, source: str) -> None:
        if source not in ("ui", "dashboard", "cli"):
            raise PermissionError(f"Login lock cannot be reset from '{source}'.")
        with self._lock:
            self._failures = 0
            self.last_error = None

    # ── login / refresh / logout ─────────────────────────────────────────
    def login(self) -> None:
        with self._lock:
            if self._failures >= self._max_failures:
                raise LoginLocked("Angel One login is locked after repeated failures; "
                                  "check the credentials and reset from the UI.")
            c = self._load()
            # A TOTP code is accepted once; never reuse a window, and do not
            # submit a code that is about to roll over.
            window = int(self._wall() // 30)
            if window == self._last_totp_window or seconds_remaining(self._wall()) < 2:
                self._sleep(seconds_remaining(self._wall()) + 0.5)
                window = int(self._wall() // 30)
            code = totp(c.totp_secret, self._wall())
            api_key, client_code = c.api_key, c.client_code
            try:
                data = self._http.request("login", {"clientcode": c.client_code,
                                                    "password": c.pin, "totp": code},
                                          api_key=c.api_key)
            except AngelApiError as e:
                self._failures += 1
                self.last_error = f"login rejected ({e.code or 'error'})"
                raise
            finally:
                self._last_totp_window = window
                del c   # PIN and TOTP secret leave scope here
            if not isinstance(data, dict) or not data.get("jwtToken") or not data.get("feedToken"):
                self._failures += 1
                self.last_error = "login response missing tokens"
                raise AngelApiError("login response missing tokens")
            self._api_key, self._client_code = api_key, client_code
            now = self._clock()
            self._tokens = _Tokens(data["jwtToken"], data.get("refreshToken", ""), data["feedToken"],
                                   now, _next_midnight(now))
            self._failures = 0
            self.last_error = None

    def refresh(self) -> None:
        with self._lock:
            t = self._tokens
            if t is None or not t.refresh:
                raise TokenError("nothing to refresh", "AG8003")
            data = self._http.request("token", {"refreshToken": t.refresh},
                                      api_key=self._api_key, jwt=t.jwt)
            if not isinstance(data, dict) or not data.get("jwtToken"):
                raise TokenError("refresh returned no token")
            self._tokens = _Tokens(data["jwtToken"], data.get("refreshToken") or t.refresh,
                                   data.get("feedToken") or t.feed, t.issued_at, t.expires_at)

    def logout(self) -> None:
        with self._lock:
            t = self._tokens
            if t is not None and self.logged_in:
                try:
                    self._http.request("logout", {"clientcode": self._client_code},
                                       api_key=self._api_key, jwt=t.jwt)
                except BrokerError:
                    pass
            self._tokens = None

    def ensure(self) -> None:
        with self._lock:
            t = self._tokens
            if t is None or self._clock() >= t.expires_at - self._renew_before:
                self._tokens = None
                self.login()

    # ── authenticated calls ──────────────────────────────────────────────
    def call(self, route: str, body: Optional[dict] = None):
        with self._lock:
            self.ensure()
            try:
                return self._http.request(route, body, api_key=self._api_key, jwt=self._tokens.jwt)
            except TokenError:
                pass
            try:
                self.refresh()
                return self._http.request(route, body, api_key=self._api_key, jwt=self._tokens.jwt)
            except TokenError:
                pass
            self._tokens = None
            self.login()
            return self._http.request(route, body, api_key=self._api_key, jwt=self._tokens.jwt)

    def feed_credentials(self) -> FeedCredentials:
        with self._lock:
            self.ensure()
            t = self._tokens
            return FeedCredentials(t.jwt, self._api_key, self._client_code, t.feed)
