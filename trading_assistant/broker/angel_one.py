"""
AngelOneBroker — READ-ONLY in this build.

Implements every read of the Broker interface against SmartAPI (funds,
positions, holdings, order book, trade book, order lookup by tag, quotes).
place_order / modify_order / cancel_order raise LiveTradingDisabled and make
no network call; the HTTP client has no route for them either.

Response field names follow SmartAPI's documented payloads. Anything the
broker returns that cannot be interpreted is an error, never a guess: an
unrecognised order status maps to UNKNOWN, a missing cash figure means the
account is unverified.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

from ..config import LiveTradingDisabled
from ..models import (AccountState, Order, OrderRequest, OrderStatus,
                      OrderType, Purpose, Quote, Side)
from ..session import IST, now_ist
from .angel_session import AngelSession
from .base import Broker, BrokerError
from .instruments import InstrumentMaster
from .market_feed import MarketFeed

# Angel One `orderstatus` → our status. Anything not listed is UNKNOWN.
_WORKING = {"open", "open pending", "trigger pending", "validation pending",
            "put order req received", "modify pending", "modify validation pending",
            "modified", "cancel pending", "after market order req received",
            "amo req received"}
_STATUS = {"complete": OrderStatus.FILLED, "rejected": OrderStatus.REJECTED,
           "cancelled": OrderStatus.CANCELLED}
_ORDER_TYPES = {"MARKET": OrderType.MARKET, "LIMIT": OrderType.LIMIT,
                "STOPLOSS_LIMIT": OrderType.STOPLOSS_LIMIT,
                "STOPLOSS_MARKET": OrderType.STOPLOSS_MARKET}
_PURPOSE_BY_PREFIX = {"EN-": Purpose.ENTRY, "SL-": Purpose.STOP, "EX-": Purpose.EXIT}


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default=0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _sym(trading_symbol: str) -> str:
    s = str(trading_symbol or "").upper()
    return s[:-3] if s.endswith("-EQ") else s


def map_status(raw: str, filled: int) -> OrderStatus:
    s = str(raw or "").strip().lower()
    if s in _STATUS:
        return _STATUS[s]
    if s in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.OPEN
    return OrderStatus.UNKNOWN


def map_order(row: dict) -> Order:
    filled = _i(row.get("filledshares"))
    tag = str(row.get("ordertag") or "")
    purpose = next((p for pre, p in _PURPOSE_BY_PREFIX.items() if tag.startswith(pre)), Purpose.EXTERNAL)
    return Order(
        tag=tag or f"EXT-{row.get('orderid', '')}",
        symbol=_sym(row.get("tradingsymbol")),
        side=Side.BUY if str(row.get("transactiontype", "")).upper() == "BUY" else Side.SELL,
        qty=_i(row.get("quantity")),
        order_type=_ORDER_TYPES.get(str(row.get("ordertype", "")).upper(), OrderType.LIMIT),
        purpose=purpose,
        status=map_status(row.get("orderstatus") or row.get("status"), filled),
        broker_order_id=str(row.get("orderid") or "") or None,
        filled_qty=filled,
        avg_price=_f(row.get("averageprice")),
        price=_f(row.get("price")) or None,
        trigger_price=_f(row.get("triggerprice")) or None,
        message=str(row.get("text") or "")[:200],
    )


def _rows(data) -> list[dict]:
    """SmartAPI returns data: null for an empty book."""
    if data is None:
        return []
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    raise BrokerError("unexpected response shape (expected a list)")


class AngelOneBroker(Broker):
    is_paper = False
    read_only = True

    def __init__(self, session: AngelSession, instruments: InstrumentMaster, *,
                 feed: Optional[MarketFeed] = None, clock: Callable[[], datetime] = now_ist,
                 max_feed_age_seconds: float = 15.0):
        self.session = session
        self.instruments = instruments
        self.feed = feed
        self.clock = clock
        self.max_feed_age = max_feed_age_seconds

    # ── writes: disabled ─────────────────────────────────────────────────
    def place_order(self, req: OrderRequest) -> str:
        raise LiveTradingDisabled("Angel One order placement is disabled in this build.")

    def modify_order(self, broker_order_id, *, qty=None, price=None, trigger_price=None) -> None:
        raise LiveTradingDisabled("Angel One order modification is disabled in this build.")

    def cancel_order(self, broker_order_id: str) -> None:
        raise LiveTradingDisabled("Angel One order cancellation is disabled in this build.")

    # ── account ──────────────────────────────────────────────────────────
    def funds(self) -> AccountState:
        d = self.session.call("rms")
        if not isinstance(d, dict) or d.get("availablecash") in (None, ""):
            raise BrokerError("funds response has no availablecash; account unverified")
        return AccountState(available_cash=_f(d["availablecash"]), verified=True,
                            verified_at=self.clock())

    def funds_detail(self) -> dict:
        d = self.session.call("rms")
        if not isinstance(d, dict):
            raise BrokerError("unexpected funds response")
        keys = ("net", "availablecash", "availableintradaypayin", "availablelimitmargin",
                "collateral", "m2munrealized", "m2mrealized", "utiliseddebits")
        return {k: _f(d.get(k)) for k in keys if k in d}

    def positions(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in _rows(self.session.call("positions")):
            if str(r.get("exchange", "NSE")).upper() != "NSE":
                continue
            q = _i(r.get("netqty"))
            if q:
                s = _sym(r.get("tradingsymbol"))
                out[s] = out.get(s, 0) + q
        return out

    def positions_detail(self) -> list[dict]:
        return [{"symbol": _sym(r.get("tradingsymbol")), "exchange": r.get("exchange"),
                 "product": r.get("producttype"), "netqty": _i(r.get("netqty")),
                 "avg_price": _f(r.get("avgnetprice") or r.get("netprice")),
                 "ltp": _f(r.get("ltp")), "pnl": _f(r.get("pnl"))}
                for r in _rows(self.session.call("positions"))]

    def holdings(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in _rows(self.session.call("holdings")):
            q = _i(r.get("quantity")) + _i(r.get("t1quantity"))
            if q:
                out[_sym(r.get("tradingsymbol"))] = q
        return out

    def holdings_detail(self) -> list[dict]:
        return [{"symbol": _sym(r.get("tradingsymbol")), "quantity": _i(r.get("quantity")),
                 "t1_quantity": _i(r.get("t1quantity")), "avg_price": _f(r.get("averageprice")),
                 "ltp": _f(r.get("ltp")), "pnl": _f(r.get("profitandloss"))}
                for r in _rows(self.session.call("holdings"))]

    # ── orders (read) ────────────────────────────────────────────────────
    def order_book(self) -> list[Order]:
        return [map_order(r) for r in _rows(self.session.call("order_book"))]

    def trade_book(self) -> list[dict]:
        return [{"order_id": str(r.get("orderid", "")), "fill_id": str(r.get("fillid", "")),
                 "symbol": _sym(r.get("tradingsymbol")),
                 "side": str(r.get("transactiontype", "")).upper(),
                 "qty": _i(r.get("fillsize")), "price": _f(r.get("fillprice")),
                 "time": r.get("filltime")}
                for r in _rows(self.session.call("trade_book"))]

    def get_order(self, broker_order_id: str) -> Order:
        for o in self.order_book():
            if o.broker_order_id == broker_order_id:
                return o
        raise BrokerError(f"order {broker_order_id} not in today's order book")

    def find_order_by_tag(self, tag: str) -> Optional[Order]:
        rows = _rows(self.session.call("order_book"))
        if rows and not any("ordertag" in r for r in rows):
            # Without the tag field we cannot prove absence — fail closed.
            raise BrokerError("order book carries no ordertag field; cannot reconcile by tag")
        for r in rows:
            if str(r.get("ordertag") or "") == tag:
                return map_order(r)
        return None

    # ── market data ──────────────────────────────────────────────────────
    def quote(self, symbol: str) -> Quote:
        """Feed tick if fresh, otherwise one REST quote. The Quote carries the
        exchange's own timestamp so staleness is judged on market time."""
        inst = self.instruments.get(symbol)
        if self.feed is not None:
            q = self.feed.quote(inst.symbol)
            if q and (self.clock() - q.ts).total_seconds() <= self.max_feed_age:
                return q
        d = self.session.call("quote", {"mode": "FULL", "exchangeTokens": {"NSE": [inst.token]}})
        fetched = (d or {}).get("fetched") if isinstance(d, dict) else None
        if not fetched:
            raise BrokerError(f"no quote returned for {inst.symbol}")
        row = fetched[0]
        ltp = _f(row.get("ltp"))
        ts_raw = row.get("exchFeedTime") or row.get("exchTradeTime")
        try:
            ts = datetime.strptime(str(ts_raw), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
        except (TypeError, ValueError):
            raise BrokerError(f"quote for {inst.symbol} has no exchange timestamp") from None
        if ltp <= 0:
            raise BrokerError(f"invalid LTP for {inst.symbol}")
        return Quote(inst.symbol, ltp, ts)
