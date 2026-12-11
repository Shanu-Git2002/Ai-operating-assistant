"""
Minimal Angel One SmartAPI REST client — read-only endpoints plus auth.

Why not the official `smartapi-python` SDK (v1.5.5, checked 2026-11-02):
  * on import it calls a third-party IP lookup service, then hardcodes a fixed
    public IP into every request header regardless of the result;
  * on any failed request it writes the full request body (clientcode, PIN,
    TOTP) and headers (API key, bearer token) to logs/<date>/app.log in plain
    text, in whatever directory the app was started from;
  * its WebSocket client disables TLS certificate verification (CERT_NONE)
    while sending the JWT in the handshake headers;
  * the wheel installs a top-level package literally named `test`.
The endpoints, headers and payloads below are the same ones the SDK uses
(SmartApi/smartConnect.py, `_routes`), so behaviour matches the official API.

Order placement, modification and cancellation are deliberately NOT here.
"""
from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

import requests

from .base import BrokerError, BrokerUnavailable

BASE_URL = "https://apiconnect.angelone.in"


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    per_second: int
    per_minute: Optional[int] = None
    auth: bool = True


# Limits from Angel One's published rate-limit table (SmartAPI forum, topic
# 4387, moderator post). We stay at or below them; the broker enforces them too.
ROUTES: dict[str, Route] = {
    "login":      Route("POST", "/rest/auth/angelbroking/user/v1/loginByPassword", 1, auth=False),
    "token":      Route("POST", "/rest/auth/angelbroking/jwt/v1/generateTokens", 1),
    "profile":    Route("GET",  "/rest/secure/angelbroking/user/v1/getProfile", 3),
    "logout":     Route("POST", "/rest/secure/angelbroking/user/v1/logout", 1),
    "rms":        Route("GET",  "/rest/secure/angelbroking/user/v1/getRMS", 2),
    "order_book": Route("GET",  "/rest/secure/angelbroking/order/v1/getOrderBook", 1),
    "trade_book": Route("GET",  "/rest/secure/angelbroking/order/v1/getTradeBook", 1),
    "positions":  Route("GET",  "/rest/secure/angelbroking/order/v1/getPosition", 1),
    "holdings":   Route("GET",  "/rest/secure/angelbroking/portfolio/v1/getHolding", 1),
    "ltp":        Route("POST", "/rest/secure/angelbroking/order/v1/getLtpData", 10, 500),
    "quote":      Route("POST", "/rest/secure/angelbroking/market/v1/quote", 10, 500),
    "candles":    Route("POST", "/rest/secure/angelbroking/historical/v1/getCandleData", 3, 180),
}

# Routes that would change account state. Listed only so a test can assert
# that none of them is reachable through this client.
FORBIDDEN_PATH_FRAGMENTS = ("placeOrder", "modifyOrder", "cancelOrder", "convertPosition",
                            "gtt/v1/createRule", "gtt/v1/modifyRule", "gtt/v1/cancelRule",
                            "edis", "generateTPIN")

TOKEN_ERROR_CODES = {"AG8001", "AG8002", "AG8003"}   # invalid / expired / missing token


class AngelApiError(BrokerError):
    def __init__(self, message: str, code: str = "", http_status: int = 0):
        super().__init__(f"{code or 'ERROR'}: {message}" if code else message)
        self.code = code
        self.http_status = http_status


class TokenError(AngelApiError):
    """The session token was rejected — refresh or log in again."""


class RateLimited(BrokerUnavailable):
    pass


def _local_ip() -> str:
    # UDP "connect" picks the outbound interface without sending a packet.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _mac() -> str:
    return ":".join(f"{(uuid.getnode() >> s) & 0xFF:02x}" for s in range(40, -1, -8))


class _Limiter:
    """Sliding-window limiter per route. Waits briefly rather than tripping the
    broker's own limit; raises RateLimited if the wait would be long."""

    def __init__(self, clock: Callable[[], float], sleep: Callable[[float], None], max_wait: float = 2.0):
        self._clock, self._sleep, self._max_wait = clock, sleep, max_wait
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def acquire(self, name: str, route: Route) -> None:
        while True:
            with self._lock:
                now = self._clock()
                q = self._hits.setdefault(name, deque())
                while q and now - q[0] >= 60:
                    q.popleft()
                last_sec = sum(1 for t in q if now - t < 1)
                wait = 0.0
                if last_sec >= route.per_second:
                    wait = max(wait, 1 - (now - [t for t in q if now - t < 1][0]))
                if route.per_minute and len(q) >= route.per_minute:
                    wait = max(wait, 60 - (now - q[0]))
                if wait <= 0:
                    q.append(now)
                    return
            if wait > self._max_wait:
                raise RateLimited(f"client-side rate limit for {name}; retry in {wait:.1f}s")
            self._sleep(wait)


class AngelHttp:
    def __init__(self, *, public_ip: str = "", timeout: float = 7.0,
                 session: Optional[requests.Session] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 base_url: str = BASE_URL):
        self._s = session or requests.Session()
        self._timeout = timeout
        self._base = base_url.rstrip("/")
        self._local_ip = _local_ip()
        # The registered static IP, if any. Angel One checks the real source
        # address of order requests; this header is informational for reads.
        self._public_ip = public_ip or self._local_ip
        self._mac = _mac()
        self._limiter = _Limiter(clock, sleep)

    def __repr__(self) -> str:
        return f"AngelHttp(base={self._base!r})"

    def _headers(self, api_key: str, jwt: Optional[str]) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": self._local_ip,
            "X-ClientPublicIP": self._public_ip,
            "X-MACAddress": self._mac,
            "X-PrivateKey": api_key,
        }
        if jwt:
            h["Authorization"] = f"Bearer {jwt}"
        return h

    def request(self, name: str, body: Optional[dict] = None, *, api_key: str,
                jwt: Optional[str] = None):
        """Return the `data` member of a successful response. Never logs the
        request body or headers; exceptions carry only route, code and message."""
        route = ROUTES[name]
        if any(f in route.path for f in FORBIDDEN_PATH_FRAGMENTS):   # belt and braces
            raise BrokerError(f"route {name} is not permitted")
        if route.auth and not jwt:
            raise TokenError("no session token", "AG8003")
        self._limiter.acquire(name, route)
        url = self._base + route.path
        try:
            r = self._s.request(route.method, url, headers=self._headers(api_key, jwt),
                                data=json.dumps(body) if body is not None else None,
                                timeout=self._timeout, verify=True, allow_redirects=False)
        except requests.Timeout:
            raise BrokerUnavailable(f"{name}: timeout") from None
        except requests.RequestException as e:
            raise BrokerUnavailable(f"{name}: network error ({type(e).__name__})") from None

        text = r.text or ""
        if "exceeding access rate" in text.lower():
            raise RateLimited(f"{name}: broker rate limit")
        if r.status_code >= 500:
            raise BrokerUnavailable(f"{name}: HTTP {r.status_code}")
        try:
            payload = r.json()
        except ValueError:
            raise BrokerUnavailable(f"{name}: unparseable response (HTTP {r.status_code})") from None
        if not isinstance(payload, dict):
            raise BrokerUnavailable(f"{name}: unexpected response shape")

        code = str(payload.get("errorcode") or payload.get("errorCode") or "")
        msg = str(payload.get("message") or "")[:200]
        if (payload.get("error_type") == "TokenException" or code in TOKEN_ERROR_CODES
                or (r.status_code in (401, 403) and not payload.get("status"))):
            raise TokenError(msg or "token rejected", code or "AG8001", r.status_code)
        if payload.get("status") is False or payload.get("success") is False:
            raise AngelApiError(msg or "request failed", code, r.status_code)
        if r.status_code >= 400:
            raise AngelApiError(msg or f"HTTP {r.status_code}", code, r.status_code)
        return payload.get("data")
