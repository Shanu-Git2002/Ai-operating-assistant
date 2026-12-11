"""
Historical candles from SmartAPI getCandleData.

Request: {"exchange", "symboltoken", "interval", "fromdate": "YYYY-MM-DD HH:MM",
"todate": ...}; response data: [[iso_ts, open, high, low, close, volume], ...].

Long ranges are split into chunks no larger than the per-interval maximum
(SmartAPI docs table; also stated by a SmartAPI moderator for 1m/5m). The
broker allows 3 requests/s and 180/min on this route; AngelHttp enforces it.

The still-forming candle is dropped by default: a signal computed on a bar
that has not closed can appear and vanish within the same five minutes.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Callable

from .broker.angel_session import AngelSession
from .broker.base import BrokerError
from .broker.instruments import InstrumentMaster
from .models import Candle
from .session import IST, now_ist

INTERVALS = {   # name: (minutes, max days per request)
    "ONE_MINUTE": (1, 30), "THREE_MINUTE": (3, 60), "FIVE_MINUTE": (5, 100),
    "TEN_MINUTE": (10, 100), "FIFTEEN_MINUTE": (15, 200), "THIRTY_MINUTE": (30, 200),
    "ONE_HOUR": (60, 400), "ONE_DAY": (1440, 2000),
}


def parse_candles(rows) -> list[Candle]:
    out = []
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        try:
            ts = datetime.fromisoformat(str(r[0]))
            ts = ts.replace(tzinfo=IST) if ts.tzinfo is None else ts.astimezone(IST)
            o, h, l, c, v = (float(x) for x in r[1:6])
        except (TypeError, ValueError):
            continue
        if any(math.isnan(x) or x < 0 for x in (o, h, l, c, v)) or min(o, h, l, c) <= 0:
            continue
        if h < max(o, c, l) or l > min(o, c, h):
            continue   # internally inconsistent bar
        out.append(Candle(ts, o, h, l, c, v))
    return out


class HistoricalData:
    def __init__(self, session: AngelSession, instruments: InstrumentMaster,
                 clock: Callable[[], datetime] = now_ist):
        self.session = session
        self.instruments = instruments
        self.clock = clock

    def candles(self, symbol: str, interval: str, start: datetime, end: datetime | None = None,
                drop_incomplete: bool = True) -> list[Candle]:
        if interval not in INTERVALS:
            raise ValueError(f"unknown interval {interval}")
        minutes, max_days = INTERVALS[interval]
        end = end or self.clock()
        if start >= end:
            raise ValueError("start must be before end")
        inst = self.instruments.get(symbol)
        by_ts: dict[datetime, Candle] = {}
        cur = start
        while cur < end:
            nxt = min(end, cur + timedelta(days=max_days))
            data = self.session.call("candles", {
                "exchange": inst.exchange, "symboltoken": inst.token, "interval": interval,
                "fromdate": cur.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
                "todate": nxt.astimezone(IST).strftime("%Y-%m-%d %H:%M")})
            if data is not None and not isinstance(data, list):
                raise BrokerError("unexpected candle response shape")
            for c in parse_candles(data):
                by_ts[c.ts] = c
            cur = nxt
        out = sorted(by_ts.values(), key=lambda c: c.ts)
        if drop_incomplete and out:
            now = self.clock().astimezone(IST)
            if interval == "ONE_DAY":
                # Today's daily bar is still forming until the 15:30 close.
                if now.hour * 60 + now.minute < 15 * 60 + 30:
                    out = [c for c in out if c.ts.date() < now.date()]
            else:
                out = [c for c in out if c.ts + timedelta(minutes=minutes) <= now]
        return out
