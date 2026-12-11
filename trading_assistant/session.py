"""NSE cash-market session times, all in IST."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST)


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass
class MarketSession:
    open: str = "09:15"
    close: str = "15:30"
    # New entries only inside this window: skip the opening auction noise and
    # leave time to square off before the broker's own auto square-off.
    entry_start: str = "09:20"
    entry_end: str = "15:00"
    square_off: str = "15:15"
    # Exchange holidays (ISO dates). NSE publishes the list yearly; it is
    # configuration, not code, because it changes and is occasionally amended.
    holidays: list[str] = field(default_factory=list)

    def _local(self, now: datetime) -> datetime:
        if now.tzinfo is None:
            raise ValueError("naive datetime given to MarketSession — use IST-aware times")
        return now.astimezone(IST)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d.isoformat() not in set(self.holidays)

    def is_open(self, now: datetime) -> bool:
        n = self._local(now)
        return self.is_trading_day(n.date()) and _t(self.open) <= n.time() < _t(self.close)

    def entries_allowed(self, now: datetime) -> bool:
        n = self._local(now)
        return (self.is_trading_day(n.date())
                and _t(self.entry_start) <= n.time() < _t(self.entry_end))

    def past_square_off(self, now: datetime) -> bool:
        return self._local(now).time() >= _t(self.square_off)
