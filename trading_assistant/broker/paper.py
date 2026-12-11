"""
PaperBroker — a simulated exchange behind the Broker interface.

Prices are pushed in with set_price(); every push matches resting orders, so a
stop-loss fills the moment the simulated price crosses it. Failure injection
(fail_next, fail_after_accept, reject_next, partial_fill_ratio) exists so the
tests can exercise exactly the broker misbehaviour the engine must survive.

Cash is enforced: no leverage, no short selling. Every fill pays the same
Angel One charges the backtester uses (costs.fill_charges — brokerage once per
ORDER however many pieces it fills in), deducted from cash at the fill. MARKET and SL-M orders are
rejected exactly as the broker rejects them for API algos (compliance.py), so a
strategy that works in PAPER is one LIVE could actually send.
"""
from __future__ import annotations

import itertools
import math
import threading
from dataclasses import replace
from datetime import datetime
from typing import Callable, Optional

from ..compliance import PROHIBITED_ORDER_TYPES
from ..costs import ChargeSchedule, fill_charges, value_charges
from ..models import (AccountState, Order, OrderRequest, OrderStatus,
                      OrderType, Quote, Side)
from .base import Broker, BrokerUnavailable, OrderRejected


class PaperBroker(Broker):
    is_paper = True

    def __init__(self, starting_cash: float, clock: Callable[[], datetime],
                 slippage_bps: float = 5.0, product: str = "INTRADAY",
                 charges: ChargeSchedule = ChargeSchedule()):
        self.cash = float(starting_cash)
        self.product = product
        self.schedule = charges
        self.total_charges = 0.0
        self._dp_used: set[tuple[str, object]] = set()
        # defer_new: orders placed while True do not match until the NEXT
        # price update (used by replay to model "decided at the close, filled
        # at the next open", exactly as the backtester does).
        self.defer_new = False
        self._fresh: set[str] = set()
        self._clock = clock
        self.slippage = slippage_bps / 10_000
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._orders: dict[str, Order] = {}
        self._holdings: dict[str, int] = {}
        self._prices: dict[str, Quote] = {}
        self._trades: list[dict] = []
        self._triggered: set[str] = set()   # stop-limit orders whose trigger was hit
        # ── failure injection ──
        self.fail_next = 0              # next N calls raise BrokerUnavailable BEFORE accepting
        self.fail_after_accept = 0      # next N place_order calls accept, then raise
        self.reject_next: Optional[str] = None
        self.partial_fill_ratio: Optional[float] = None   # fill this share on first match, rest rests
        self.funds_fail = False
        self.place_calls = 0

    # ── helpers ──────────────────────────────────────────────────────────
    def _maybe_fail(self) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise BrokerUnavailable("simulated network timeout")

    def set_price(self, symbol: str, ltp: float, ts: Optional[datetime] = None) -> None:
        with self._lock:
            self._prices[symbol] = Quote(symbol, float(ltp), ts or self._clock())
            for o in list(self._orders.values()):
                if o.symbol == symbol and not o.status.terminal:
                    first = o.broker_order_id in self._fresh
                    self._fresh.discard(o.broker_order_id)
                    self._match(o, first=first)

    def _fill(self, o: Order, qty: int, px: float) -> None:
        if qty <= 0:
            return
        value = qty * px
        prev_value = o.avg_price * o.filled_qty
        dp = False
        if o.side is Side.SELL and self.product == "DELIVERY" and o.filled_qty == 0:
            key = (o.symbol, self._clock().date())
            dp = key not in self._dp_used
            self._dp_used.add(key)
        ch = fill_charges(o.side.value, prev_value, prev_value + value, self.product, self.schedule,
                          dp_applies=dp)["total"]
        o.charges = round(o.charges + ch, 4)
        self.total_charges = round(self.total_charges + ch, 4)
        if o.side is Side.BUY:
            self.cash -= value + ch
            self._holdings[o.symbol] = self._holdings.get(o.symbol, 0) + qty
        else:
            self.cash += value - ch
            self._holdings[o.symbol] = self._holdings.get(o.symbol, 0) - qty
        total = o.filled_qty + qty
        o.avg_price = (o.avg_price * o.filled_qty + px * qty) / total
        o.filled_qty = total
        o.status = OrderStatus.FILLED if total >= o.qty else OrderStatus.PARTIALLY_FILLED
        o.updated_at = self._clock()
        self._trades.append({"order_id": o.broker_order_id, "tag": o.tag, "symbol": o.symbol,
                             "side": o.side.value, "qty": qty, "price": round(px, 4),
                             "charges": round(ch, 4),
                             "ts": o.updated_at.isoformat()})

    def _match(self, o: Order, first: bool = False) -> None:
        q = self._prices.get(o.symbol)
        if q is None:
            return
        ltp = q.ltp
        buy = o.side is Side.BUY
        if o.order_type is OrderType.STOPLOSS_LIMIT and o.broker_order_id not in self._triggered:
            if (not buy and ltp <= o.trigger_price) or (buy and ltp >= o.trigger_price):
                self._triggered.add(o.broker_order_id)
            else:
                return
        # Marketable limit: fills at the (slipped) LTP, never worse than the limit.
        if buy:
            if ltp > o.price:
                return
            px = min(o.price, ltp * (1 + self.slippage))
        else:
            if ltp < o.price:
                return
            px = max(o.price, ltp * (1 - self.slippage))
        remaining = o.qty - o.filled_qty
        if self.partial_fill_ratio is not None:
            if not first:
                return   # illiquid: the remainder rests until cancelled
            remaining = math.floor(o.qty * self.partial_fill_ratio)
        self._fill(o, remaining, px)

    # ── Broker API ───────────────────────────────────────────────────────
    def place_order(self, req: OrderRequest) -> str:
        with self._lock:
            self.place_calls += 1
            self._maybe_fail()
            if self.reject_next:
                reason, self.reject_next = self.reject_next, None
                raise OrderRejected(reason)
            if req.qty < 1:
                raise OrderRejected("quantity must be positive")
            if req.order_type in PROHIBITED_ORDER_TYPES:
                raise OrderRejected(f"{req.order_type.value} orders are not permitted for API algos")
            if not (req.price and req.price > 0):
                raise OrderRejected("limit price required")
            if req.order_type is OrderType.STOPLOSS_LIMIT and not req.trigger_price:
                raise OrderRejected("trigger price required")
            q = self._prices.get(req.symbol)
            if q is None:
                raise OrderRejected(f"no market for {req.symbol}")
            if req.side is Side.BUY:
                need = req.qty * req.price
                need += value_charges("BUY", need, self.product, self.schedule)["total"]
                if need > self.cash:
                    raise OrderRejected("insufficient funds incl. charges (no leverage)")
            if req.side is Side.SELL:
                committed = sum(o.qty - o.filled_qty for o in self._orders.values()
                                if o.symbol == req.symbol and o.side is Side.SELL
                                and not o.status.terminal)
                if req.qty + committed > self._holdings.get(req.symbol, 0):
                    raise OrderRejected("sell quantity exceeds holdings (no short selling)")
            oid = f"P{next(self._ids):06d}"
            now = self._clock()
            o = Order(tag=req.tag, symbol=req.symbol, side=req.side, qty=req.qty,
                      order_type=req.order_type, purpose=req.purpose, status=OrderStatus.OPEN,
                      broker_order_id=oid, price=req.price, trigger_price=req.trigger_price,
                      created_at=now, updated_at=now)
            self._orders[oid] = o
            if self.defer_new:
                self._fresh.add(oid)          # first match happens on the next price
            else:
                self._match(o, first=True)
            if self.fail_after_accept > 0:
                self.fail_after_accept -= 1
                raise BrokerUnavailable("simulated timeout after the order was accepted")
            return oid

    def modify_order(self, broker_order_id, *, qty=None, price=None, trigger_price=None) -> None:
        with self._lock:
            self._maybe_fail()
            o = self._orders.get(broker_order_id)
            if o is None or o.status.terminal:
                raise OrderRejected("order not modifiable")
            if qty is not None:
                if qty < o.filled_qty:
                    raise OrderRejected("qty below filled quantity")
                o.qty = qty
            if price is not None:
                o.price = price
            if trigger_price is not None:
                o.trigger_price = trigger_price
            o.updated_at = self._clock()
            self._match(o)

    def cancel_order(self, broker_order_id: str) -> None:
        with self._lock:
            self._maybe_fail()
            o = self._orders.get(broker_order_id)
            if o is None:
                raise OrderRejected("unknown order")
            if o.status.terminal:
                raise OrderRejected(f"order already {o.status.value}")
            o.status = OrderStatus.CANCELLED
            o.updated_at = self._clock()

    def get_order(self, broker_order_id: str) -> Order:
        with self._lock:
            self._maybe_fail()
            o = self._orders.get(broker_order_id)
            if o is None:
                raise OrderRejected("unknown order")
            return replace(o)

    def find_order_by_tag(self, tag: str) -> Optional[Order]:
        with self._lock:
            self._maybe_fail()
            for o in self._orders.values():
                if o.tag == tag:
                    return replace(o)
            return None

    def order_book(self) -> list[Order]:
        with self._lock:
            self._maybe_fail()
            return [replace(o) for o in self._orders.values()]

    def trade_book(self) -> list[dict]:
        with self._lock:
            self._maybe_fail()
            return list(self._trades)

    def positions(self) -> dict[str, int]:
        with self._lock:
            self._maybe_fail()
            return {s: q for s, q in self._holdings.items() if q}

    def holdings(self) -> dict[str, int]:
        return self.positions()

    def funds(self) -> AccountState:
        with self._lock:
            self._maybe_fail()
            if self.funds_fail:
                raise BrokerUnavailable("simulated funds API failure")
            return AccountState(available_cash=self.cash, verified=True, verified_at=self._clock())

    def quote(self, symbol: str) -> Quote:
        with self._lock:
            self._maybe_fail()
            q = self._prices.get(symbol)
            if q is None:
                raise BrokerUnavailable(f"no quote for {symbol}")
            return q
