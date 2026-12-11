"""
Live market data over Angel One SmartWebSocketV2 ("smart-stream").

Protocol, from the official SDK (SmartApi/smartWebSocketV2.py, v1.5.5):
  URL      wss://smartapisocket.angelone.in/smart-stream
  headers  Authorization, x-api-key, x-client-code, x-feed-token
  request  {"correlationID", "action": 1|0, "params": {"mode", "tokenList":
            [{"exchangeType": 1, "tokens": [...]}]}}
  heartbeat  text "ping" every 10 s, server answers "pong"
  ticks    little-endian binary; prices in paise; exchange time in epoch ms
  limit    3 concurrent connections per client code (rate-limit thread)

Differences from the SDK client, on purpose:
  * TLS certificates ARE verified (the SDK passes CERT_NONE).
  * Nothing is logged to disk; tick payloads are not logged at all.
  * Reconnects forever with capped exponential backoff + jitter, re-reads
    the session credentials on every attempt (the JWT may have been renewed),
    and resubscribes everything that was requested.
  * A silent socket (no tick and no pong for `max_silence` s) is treated as
    dead and recycled — a half-open TCP connection never looks "connected".
"""
from __future__ import annotations

import json
import random
import struct
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from ..models import Quote
from ..session import IST
from .instruments import InstrumentMaster

WS_URL = "wss://smartapisocket.angelone.in/smart-stream"
EXCHANGE_TYPE = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4, "MCX": 5, "CDS": 13}
MODE_LTP, MODE_QUOTE, MODE_SNAP = 1, 2, 3
MAX_TOKENS_PER_REQUEST = 1000


def parse_packet(b: bytes) -> dict:
    """Decode one SmartStream binary tick (LTP / QUOTE / SNAP_QUOTE)."""
    if len(b) < 51:
        raise ValueError(f"packet too short ({len(b)} bytes)")
    u = lambda fmt, a, z: struct.unpack("<" + fmt, b[a:z])[0]  # noqa: E731
    token = b[2:27].split(b"\x00", 1)[0].decode("ascii", "replace")
    out = {
        "mode": u("B", 0, 1),
        "exchange_type": u("B", 1, 2),
        "token": token,
        "sequence": u("q", 27, 35),
        "exchange_ts_ms": u("q", 35, 43),
        "ltp": u("q", 43, 51) / 100.0,
    }
    if out["mode"] in (MODE_QUOTE, MODE_SNAP) and len(b) >= 123:
        out.update({
            "last_qty": u("q", 51, 59),
            "avg_price": u("q", 59, 67) / 100.0,
            "volume": u("q", 67, 75),
            "total_buy_qty": u("d", 75, 83),
            "total_sell_qty": u("d", 83, 91),
            "open": u("q", 91, 99) / 100.0,
            "high": u("q", 99, 107) / 100.0,
            "low": u("q", 107, 115) / 100.0,
            "close": u("q", 115, 123) / 100.0,
        })
    if out["mode"] == MODE_SNAP and len(b) >= 379:
        out.update({"upper_circuit": u("q", 347, 355) / 100.0,
                    "lower_circuit": u("q", 355, 363) / 100.0})
    return out


@dataclass
class Tick:
    symbol: str
    ltp: float
    exchange_ts: datetime
    received_at: float   # local wall clock, seconds
    data: dict


class MarketFeed:
    def __init__(self, credentials: Callable[[], object], instruments: InstrumentMaster, *,
                 ws_factory: Optional[Callable] = None,
                 wall: Callable[[], float] = time.time,
                 heartbeat_seconds: float = 10.0,
                 max_silence_seconds: float = 30.0,
                 backoff: tuple[float, ...] = (1, 2, 4, 8, 16, 30, 60),
                 on_tick: Optional[Callable[[Tick], None]] = None,
                 url: str = WS_URL):
        self._creds = credentials
        self._inst = instruments
        self._factory = ws_factory or self._default_factory
        self._wall = wall
        self._hb = heartbeat_seconds
        self._max_silence = max_silence_seconds
        self._backoff = backoff
        self._on_tick = on_tick
        self._url = url
        self._lock = threading.RLock()
        self._ticks: dict[str, Tick] = {}
        self._wanted: dict[int, set[str]] = {}       # mode -> symbols
        self._ws = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._hb_thread: Optional[threading.Thread] = None
        self.connected = False
        self.reconnects = 0
        self.attempt = 0
        self.last_message_at: Optional[float] = None
        self.last_pong_at: Optional[float] = None
        self.last_error: Optional[str] = None

    @staticmethod
    def _default_factory(url, header, on_open, on_message, on_error, on_close):
        import websocket   # websocket-client
        return websocket.WebSocketApp(url, header=header, on_open=on_open, on_message=on_message,
                                      on_error=on_error, on_close=on_close)

    # ── subscriptions ────────────────────────────────────────────────────
    def subscribe(self, symbols, mode: int = MODE_QUOTE) -> None:
        syms = {self._inst.get(s).symbol for s in symbols}
        with self._lock:
            self._wanted.setdefault(mode, set()).update(syms)
            if self.connected:
                self._send_subscription(mode, syms, action=1)

    def unsubscribe(self, symbols, mode: int = MODE_QUOTE) -> None:
        syms = {self._inst.get(s).symbol for s in symbols}
        with self._lock:
            self._wanted.get(mode, set()).difference_update(syms)
            if self.connected:
                self._send_subscription(mode, syms, action=0)

    def _send_subscription(self, mode: int, symbols: set[str], action: int) -> None:
        by_ex: dict[int, list[str]] = {}
        for s in sorted(symbols):
            i = self._inst.get(s)
            by_ex.setdefault(EXCHANGE_TYPE[i.exchange], []).append(i.token)
        for ex, toks in by_ex.items():
            for k in range(0, len(toks), MAX_TOKENS_PER_REQUEST):
                msg = {"correlationID": f"jv{int(self._wall()) % 10**8:08d}"[:10], "action": action,
                       "params": {"mode": mode,
                                  "tokenList": [{"exchangeType": ex,
                                                 "tokens": toks[k:k + MAX_TOKENS_PER_REQUEST]}]}}
                self._ws.send(json.dumps(msg))

    # ── callbacks ────────────────────────────────────────────────────────
    def _on_open(self, ws) -> None:
        with self._lock:
            self.connected = True
            self.attempt = 0
            self.last_message_at = self._wall()
            self.last_error = None
            for mode, syms in self._wanted.items():
                if syms:
                    self._send_subscription(mode, syms, action=1)

    def _on_message(self, ws, message) -> None:
        now = self._wall()
        self.last_message_at = now
        if isinstance(message, str):
            if message == "pong":
                self.last_pong_at = now
            return
        try:
            d = parse_packet(message)
        except (ValueError, struct.error):
            return
        inst = self._inst.by_token(d["token"])
        if inst is None or d["ltp"] <= 0:
            return
        ex_ts = datetime.fromtimestamp(d["exchange_ts_ms"] / 1000.0, IST)
        tick = Tick(inst.symbol, d["ltp"], ex_ts, now, d)
        with self._lock:
            self._ticks[inst.symbol] = tick
        if self._on_tick:
            try:
                self._on_tick(tick)
            except Exception:
                pass

    def _on_error(self, ws, error) -> None:
        # Exception text from websocket-client never contains our headers.
        self.last_error = type(error).__name__ if isinstance(error, BaseException) else str(error)[:120]

    def _on_close(self, ws, *args) -> None:
        self.connected = False

    # ── lifecycle ────────────────────────────────────────────────────────
    def _connect_once(self) -> None:
        c = self._creds()
        header = {"Authorization": c.jwt, "x-api-key": c.api_key,
                  "x-client-code": c.client_code, "x-feed-token": c.feed_token}
        ws = self._factory(self._url, header, self._on_open, self._on_message,
                           self._on_error, self._on_close)
        self._ws = ws
        # No sslopt: websocket-client verifies the server certificate by default.
        ws.run_forever(ping_interval=0)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._connect_once()
            except Exception as e:
                self.last_error = f"connect failed: {type(e).__name__}"
            self.connected = False
            if self._stop.is_set():
                break
            delay = self._backoff[min(self.attempt, len(self._backoff) - 1)]
            delay *= 1 + random.uniform(-0.2, 0.2)
            self.attempt += 1
            self.reconnects += 1
            self._stop.wait(delay)

    def _heartbeat(self) -> None:
        while not self._stop.wait(self._hb):
            self.heartbeat_tick()

    def heartbeat_tick(self) -> None:
        """One heartbeat step: ping, and recycle a socket that went silent."""
        ws = self._ws
        if not self.connected or ws is None:
            return
        try:
            ws.send("ping")
        except Exception:
            self.last_error = "heartbeat send failed"
        last = self.last_message_at or 0
        if self._wall() - last > self._max_silence:
            self.last_error = "feed silent; reconnecting"
            self.connected = False
            try:
                ws.close()
            except Exception:
                pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="angel-feed", daemon=True)
        self._hb_thread = threading.Thread(target=self._heartbeat, name="angel-feed-hb", daemon=True)
        self._thread.start()
        self._hb_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        for t in (self._thread, self._hb_thread):
            if t:
                t.join(timeout)
        self.connected = False

    # ── reading ──────────────────────────────────────────────────────────
    def quote(self, symbol: str) -> Optional[Quote]:
        """Latest tick as a Quote, timestamped with the EXCHANGE time so the
        risk engine's staleness check measures market age, not socket age."""
        t = self._ticks.get(symbol.upper())
        return Quote(t.symbol, t.ltp, t.exchange_ts) if t else None

    def tick(self, symbol: str) -> Optional[Tick]:
        return self._ticks.get(symbol.upper())

    def stale_symbols(self, now: datetime, max_age_seconds: float) -> list[str]:
        out = []
        for syms in self._wanted.values():
            for s in syms:
                t = self._ticks.get(s)
                if t is None or (now - t.exchange_ts).total_seconds() > max_age_seconds:
                    out.append(s)
        return sorted(set(out))

    def health(self) -> dict:
        now = self._wall()
        return {"connected": self.connected,
                "reconnects": self.reconnects,
                "subscribed": sorted({s for v in self._wanted.values() for s in v}),
                "seconds_since_message": round(now - self.last_message_at, 1) if self.last_message_at else None,
                "seconds_since_pong": round(now - self.last_pong_at, 1) if self.last_pong_at else None,
                "last_error": self.last_error}
