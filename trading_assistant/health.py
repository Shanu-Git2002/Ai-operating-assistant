"""
Broker connection health, and the bridge that feeds live Angel One prices
into the PaperBroker so PAPER mode trades simulated orders on real ticks.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

from .broker.angel_session import AngelSession
from .broker.base import BrokerError
from .broker.market_feed import MarketFeed, Tick
from .broker.paper import PaperBroker
from .session import MarketSession, now_ist


class BrokerHealth:
    """OK       session valid, account readable, feed connected and fresh
       DEGRADED something is off but trading data is still trustworthy
       DOWN     the account or the market data cannot be verified"""

    def __init__(self, session: AngelSession, feed: Optional[MarketFeed], market: MarketSession,
                 *, clock: Callable[[], datetime] = now_ist, max_tick_age_seconds: float = 15.0):
        self.session, self.feed, self.market = session, feed, market
        self.clock = clock
        self.max_tick_age = max_tick_age_seconds
        self.failures = 0
        self.last: dict = {}

    def check(self) -> dict:
        now = self.clock()
        problems: list[str] = []
        account_ok = False
        try:
            self.session.call("rms")
            account_ok = True
            self.failures = 0
        except BrokerError as e:
            self.failures += 1
            problems.append(f"account unreadable: {type(e).__name__}")
        feed = self.feed.health() if self.feed else None
        stale: list[str] = []
        if self.feed is None:
            problems.append("no market feed")
        else:
            if not self.feed.connected:
                problems.append("market feed disconnected")
            if self.market.is_open(now):
                stale = self.feed.stale_symbols(now, self.max_tick_age)
                if stale:
                    problems.append(f"stale prices: {', '.join(stale)}")
        if not account_ok or (self.feed is not None and not self.feed.connected
                              and self.market.is_open(now)):
            state = "DOWN"
        elif problems:
            state = "DEGRADED"
        else:
            state = "OK"
        self.last = {"at": now.isoformat(), "state": state, "problems": problems,
                     "session": self.session.status(), "feed": feed, "stale_symbols": stale,
                     "consecutive_failures": self.failures}
        return self.last


def bridge_feed_to_paper(feed: MarketFeed, paper: PaperBroker) -> Callable[[Tick], None]:
    """Return an on_tick callback that pushes every live tick into the paper
    broker (with the exchange timestamp), so resting paper orders match
    against real prices."""
    def _on_tick(t: Tick) -> None:
        paper.set_price(t.symbol, t.ltp, t.exchange_ts)
    return _on_tick
