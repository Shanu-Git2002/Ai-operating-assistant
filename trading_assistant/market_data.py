"""
Public NSE candles from Yahoo Finance's chart endpoint, for analysis while no
Angel One login exists.

Unofficial and possibly delayed: callers must show SOURCE next to anything
derived from it. Read-only, HTTPS with certificate verification, no
credentials, and a short in-memory cache so a voice conversation cannot hammer
the endpoint. Only CLOSED bars are returned; the forming bar is dropped.
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, time as dtime, timedelta
from typing import Callable
from urllib.parse import quote

import requests

from .models import Candle
from .session import IST, now_ist

SOURCE = "Yahoo Finance (public, unofficial, may be delayed)"
_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}.NS"
# interval -> (yahoo interval, yahoo range, bar minutes)
INTERVALS = {"FIVE_MINUTE": ("5m", "30d", 5), "FIFTEEN_MINUTE": ("15m", "60d", 15),
             "ONE_DAY": ("1d", "2y", 1440)}
SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,19}$")
CACHE_SECONDS = 60.0
# NSE closes 15:30 IST; allow a few minutes for the day bar to settle at the source.
DAILY_CLOSED_AFTER = dtime(15, 40)


class MarketDataError(Exception):
    """Data could not be fetched or parsed. The message is safe to speak."""


class YahooCandles:
    source = SOURCE

    def __init__(self, get: Callable = requests.get, clock: Callable[[], datetime] = now_ist,
                 mono: Callable[[], float] = time.monotonic, timeout: float = 15.0):
        self._get, self._clock, self._mono, self.timeout = get, clock, mono, timeout
        self._cache: dict[tuple[str, str], tuple[float, list[Candle]]] = {}
        self._lock = threading.Lock()

    def candles(self, symbol: str, interval: str = "FIFTEEN_MINUTE") -> list[Candle]:
        sym = (symbol or "").strip().upper()
        if not SYMBOL_RE.match(sym):
            raise MarketDataError(f"'{symbol}' is not a valid NSE symbol")
        if interval not in INTERVALS:
            raise MarketDataError(f"unsupported interval {interval}")
        key = (sym, interval)
        with self._lock:
            hit = self._cache.get(key)
            if hit and self._mono() - hit[0] < CACHE_SECONDS:
                return list(hit[1])
        iv, rng, minutes = INTERVALS[interval]
        try:
            r = self._get(_URL.format(sym=quote(sym, safe="")), params={"interval": iv, "range": rng},
                          headers={"User-Agent": "Mozilla/5.0"}, timeout=self.timeout)
        except requests.RequestException as e:
            raise MarketDataError(f"market data unavailable ({type(e).__name__})") from None
        if r.status_code == 404:
            raise MarketDataError(f"{sym} was not found on NSE")
        if r.status_code != 200:
            raise MarketDataError(f"market data unavailable (HTTP {r.status_code})")
        try:
            res = r.json()["chart"]["result"][0]
            stamps = res.get("timestamp") or []
            q = res["indicators"]["quote"][0]
        except (ValueError, KeyError, IndexError, TypeError):
            raise MarketDataError("market data came back in an unexpected format") from None

        now, out = self._clock(), []
        for i, t in enumerate(stamps):
            try:
                o, h, l, c, v = (q[k][i] for k in ("open", "high", "low", "close", "volume"))
            except (KeyError, IndexError, TypeError):
                continue
            if None in (o, h, l, c, v) or (minutes < 1440 and v == 0):
                continue
            ts = datetime.fromtimestamp(t, IST)
            if minutes < 1440 and ts + timedelta(minutes=minutes) > now:
                continue                                   # still forming
            if minutes >= 1440 and (ts.date() > now.date()
                                    or ts.date() == now.date() and now.time() < DAILY_CLOSED_AFTER):
                continue                                   # today's daily bar is not closed yet
            o, h, l, c = (round(float(x), 2) for x in (o, h, l, c))
            if min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c, h):
                continue
            out.append(Candle(ts, o, h, l, c, float(v)))
        if not out:
            raise MarketDataError(f"no closed candles available for {sym}")
        with self._lock:
            self._cache[key] = (self._mono(), out)
        return list(out)
