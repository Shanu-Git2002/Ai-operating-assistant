"""
Execution engine: watchlist → signal → risk → order → verified fill → protective
stop → exit → recorded trade.

One cycle at a time (an RLock serialises run_cycle, sync and emergency_stop),
so two triggers firing together cannot both place the same order. Duplicate
protection is layered: a deterministic tag per signal (UNIQUE in SQLite), a
risk check for active orders on the symbol, and a no-averaging check.

Order types follow the exchange rules for API algos (compliance.py): no
MARKET or SL-M. Entries and exits are marketable LIMIT orders; the protective
stop is STOPLOSS_LIMIT. Once an exit is decided it is recorded on the position
and re-priced until it fills, so a limit that the market ran away from does
not leave the position stranded.

A timed-out place_order leaves the order UNKNOWN. It is never retried; it is
looked up by tag on the next sync, and until it is resolved all new entries
are blocked.
"""
from __future__ import annotations

import hashlib
import math
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from .broker.base import Broker, BrokerError, BrokerUnavailable, OrderRejected
from .compliance import OUR_MAX_ORDERS_PER_SECOND, ComplianceError, check_order
from .costs import ChargeSchedule, fill_charges
from .config import ConfigError, LiveTradingDisabled, TradingConfig
from .kill_switch import KillSwitch
from .models import (Action, Candle, Mode, Order, OrderRequest, OrderStatus,
                     OrderType, Position, Purpose, Quote, Side, Signal, tick_round)
from .risk import RiskContext, RiskDecision, RiskEngine
from .session import now_ist
from .storage import DuplicateOrderError, Storage
from .strategy import EmaRsiBreakoutStrategy


def entry_tag(sig: Signal) -> str:
    """Same signal → same tag, across cycles, threads and restarts.
    20 chars max: the length Angel One accepts for an order tag."""
    raw = f"{sig.symbol}|{sig.strategy}|{sig.ts.isoformat()}|BUY"
    return "EN-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _tag(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


@dataclass
class CycleReport:
    at: datetime
    signals: list[Signal] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    rejections: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class ExecutionEngine:
    def __init__(self, config: TradingConfig, storage: Storage, broker: Optional[Broker],
                 *, clock: Callable[[], datetime] = now_ist,
                 strategy: Optional[EmaRsiBreakoutStrategy] = None,
                 kill_switch: Optional[KillSwitch] = None,
                 tick_size: Optional[Callable[[str], float]] = None,
                 charges: ChargeSchedule = ChargeSchedule()):
        config.validate()
        if config.mode is Mode.LIVE:
            raise LiveTradingDisabled("LIVE trading is disabled in this build.")
        if broker is not None and not broker.is_paper:
            raise LiveTradingDisabled("Only the paper broker may place orders in this build.")
        if config.mode is Mode.PAPER and broker is None:
            raise ConfigError("PAPER mode needs a PaperBroker.")
        self.cfg = config
        self.storage = storage
        self.broker = broker
        self.clock = clock
        self.strategy = strategy or EmaRsiBreakoutStrategy(config.strategy)
        self.risk = RiskEngine(config.limits, config.session, config.product, charges)
        self.schedule = charges
        self._dp_used: set = set()
        self.kill = kill_switch or KillSwitch(storage)
        self._lock = threading.RLock()
        self._error_streak = 0
        self._halts: dict[str, str] = {}
        self._tick_size = tick_size or (lambda _sym: 0.05)
        self._sent: deque = deque()   # real submission times, for the orders/second cap
        self._mono, self._sleep = time.monotonic, time.sleep
        now = clock()
        storage.set_config("trading_config", config.to_json(), now)
        storage.set_watchlist(config.watchlist, now)
        storage.audit(now, "system", "engine.start", {"mode": config.mode.value,
                                                       "watchlist": config.watchlist})

    @property
    def mode(self) -> Mode:
        return self.cfg.mode

    @property
    def halts(self) -> dict[str, str]:
        return dict(self._halts)

    def _price(self, symbol: str, price: float, direction: str) -> float:
        """Snap to the instrument's tick: buys round up, sells round down."""
        return tick_round(price, self._tick_size(symbol), direction)

    # ── broker plumbing ──────────────────────────────────────────────────
    def _call(self, fn, *a, **k):
        try:
            r = fn(*a, **k)
        except BrokerUnavailable:
            self._error_streak += 1
            raise
        self._error_streak = 0
        return r

    def _quote(self, symbol: str) -> Optional[Quote]:
        try:
            return self._call(self.broker.quote, symbol)
        except BrokerError:
            return None

    def _halt(self, key: str, reason: str, now: datetime, symbol: Optional[str] = None) -> None:
        if self._halts.get(key) != reason:
            self.storage.risk_event(now, "TRADING_HALTED", {"key": key, "reason": reason},
                                    severity="CRITICAL", symbol=symbol)
        self._halts[key] = reason

    def _unhalt(self, key: str, now: datetime) -> None:
        if self._halts.pop(key, None) is not None:
            self.storage.audit(now, "engine", "halt.cleared", {"key": key})

    def _context(self, symbol: str, now: datetime, tag: Optional[str] = None) -> RiskContext:
        quote = self._quote(symbol)
        try:
            account = self._call(self.broker.funds)
        except BrokerError:
            account = None
        positions = self.storage.positions()
        unrealized = 0.0
        for p in positions.values():
            q = quote if p.symbol == symbol else self._quote(p.symbol)
            # No price → assume the stop was hit. Fail closed on P&L, too.
            px = q.ltp if q else p.stop_loss
            unrealized += (px - p.avg_price) * p.qty
        return RiskContext(
            mode=self.mode, now=now, watchlist=set(self.storage.get_watchlist()),
            quote=quote, account=account, positions=positions,
            active_orders=self.storage.active_orders(),
            realized_pnl_today=self.storage.realized_pnl_on(now.date()),
            unrealized_pnl=unrealized, kill_switch_engaged=self.kill.engaged,
            broker_error_streak=self._error_streak, entry_tag=tag,
            tag_already_used=bool(tag and self.storage.has_tag(tag)),
            halted_reason="; ".join(self._halts.values()) or None)

    def _reject(self, report: Optional[CycleReport], now: datetime, symbol: str,
                kind: str, d: RiskDecision) -> None:
        detail = {"kind": kind, "codes": d.codes, "reasons": d.reasons}
        self.storage.risk_event(now, f"{kind}_REJECTED", detail, symbol=symbol)
        if report is not None:
            report.rejections.append({"symbol": symbol, **detail})

    # ── the cycle ────────────────────────────────────────────────────────
    def tick(self) -> CycleReport:
        """Manage-only cycle: sync orders, reconcile, and work stops, targets,
        square-off and pending exits at the current price — no strategy run.
        Meant to be called on every price update between bar closes."""
        with self._lock:
            now = self.clock()
            report = CycleReport(now)
            if self.mode is not Mode.ANALYSIS:
                self.sync_orders(now)
                self.reconcile(now)
                self._manage_positions(now, report)
            return report

    def run_cycle(self, candles: dict[str, list[Candle]]) -> CycleReport:
        with self._lock:
            now = self.clock()
            report = CycleReport(now)
            trading = self.mode is not Mode.ANALYSIS
            if trading:
                self.sync_orders(now)
                self.reconcile(now)
                self._manage_positions(now, report)
            for sym in self.storage.get_watchlist():
                cs = candles.get(sym)
                if not cs:
                    report.notes.append(f"{sym}: no candles")
                    continue
                sig = self.strategy.evaluate(sym, cs)
                self.storage.record_signal(sig, self.mode.value, now)
                report.signals.append(sig)
                if not trading:
                    continue
                if sig.action is Action.BUY:
                    self._try_entry(sig, now, report, bar_volume=cs[-1].volume)
                elif sig.action is Action.SELL:
                    pos = self.storage.positions().get(sym)
                    if pos:
                        self._exit(pos, "SELL_SIGNAL", now, report)
            return report

    # ── entries ──────────────────────────────────────────────────────────
    def _try_entry(self, sig: Signal, now: datetime, report: CycleReport,
                   bar_volume: Optional[float] = None) -> None:
        tag = entry_tag(sig)
        ctx = self._context(sig.symbol, now, tag)
        d = self.risk.check_entry(sig, ctx)
        if d.approved and bar_volume is not None:
            # Never more than a small share of the signal bar's traded volume.
            cap = math.floor(bar_volume * self.cfg.limits.max_bar_volume_participation)
            d.sizing["caps"]["bar_volume"] = cap
            if cap < d.qty:
                d.qty = cap
            if d.qty < 1:
                d.reject("QTY_ZERO", "Permitted quantity is zero (binding limit: bar_volume).")
        if not d.approved:
            self._reject(report, now, sig.symbol, "ENTRY", d)
            return
        buf = self.cfg.limits.limit_buffer_pct / 100
        limit = self._price(sig.symbol, ctx.quote.ltp * (1 + buf), "up")
        req = OrderRequest(sig.symbol, Side.BUY, d.qty, OrderType.LIMIT, Purpose.ENTRY, tag,
                           price=limit)
        o = self._submit(req, now, {"stop_loss": sig.stop_loss, "target": sig.target,
                                    "strategy": sig.strategy, "sizing": d.sizing})
        if o is not None:
            report.orders.append(o)

    def _throttle(self) -> None:
        """Stay under the exchange's per-second order threshold by waiting,
        never by dropping: a dropped stop-loss would leave a position naked.
        Measured on the real monotonic clock, not the (injectable) IST clock."""
        while True:
            t = self._mono()
            while self._sent and t - self._sent[0] >= 1:
                self._sent.popleft()
            if len(self._sent) < OUR_MAX_ORDERS_PER_SECOND:
                self._sent.append(t)
                return
            self._sleep(1 - (t - self._sent[0]) + 0.001)

    def _submit(self, req: OrderRequest, now: datetime, meta: dict) -> Optional[Order]:
        try:
            check_order(req)
        except ComplianceError as e:
            self.storage.risk_event(now, "COMPLIANCE_BLOCKED", {"tag": req.tag, "reason": str(e)},
                                    severity="CRITICAL", symbol=req.symbol)
            return None
        self._throttle()
        o = Order(tag=req.tag, symbol=req.symbol, side=req.side, qty=req.qty,
                  order_type=req.order_type, purpose=req.purpose, status=OrderStatus.PENDING,
                  price=req.price, trigger_price=req.trigger_price, created_at=now,
                  updated_at=now, meta=meta)
        try:
            self.storage.insert_order(o, self.mode.value)   # UNIQUE(tag): last-line duplicate guard
        except DuplicateOrderError:
            self.storage.risk_event(now, "DUPLICATE_BLOCKED", {"tag": req.tag}, symbol=req.symbol)
            return None
        self.storage.audit(now, "engine", "order.submit",
                           {"tag": req.tag, "symbol": req.symbol, "side": req.side.value,
                            "qty": req.qty, "type": req.order_type.value, "purpose": req.purpose.value})
        try:
            o.broker_order_id = self._call(self.broker.place_order, req)
        except OrderRejected as e:
            o.status, o.message, o.updated_at = OrderStatus.REJECTED, str(e), now
            self.storage.update_order(o)
            self.storage.risk_event(now, "ORDER_REJECTED", {"tag": o.tag, "reason": str(e)},
                                    symbol=o.symbol)
            return o
        except BrokerError as e:
            o.status, o.message, o.updated_at = OrderStatus.UNKNOWN, str(e), now
            self.storage.update_order(o)
            self.storage.risk_event(now, "ORDER_STATE_UNKNOWN", {"tag": o.tag, "error": str(e)},
                                    severity="CRITICAL", symbol=o.symbol)
            return o
        o.status, o.updated_at = OrderStatus.OPEN, now
        self.storage.update_order(o)
        self._refresh(o, now)
        return self.storage.get_order(o.tag)

    # ── order state ──────────────────────────────────────────────────────
    def sync_orders(self, now: Optional[datetime] = None) -> None:
        with self._lock:
            now = now or self.clock()
            lim = self.cfg.limits
            for o in self.storage.active_orders():
                self._refresh(o, now)
                o = self.storage.get_order(o.tag)
                if (o.purpose is Purpose.ENTRY and not o.status.terminal
                        and o.status is not OrderStatus.UNKNOWN
                        and (now - o.created_at).total_seconds() >= lim.entry_fill_timeout_seconds):
                    # Partial (or no) fill after the timeout: cancel the rest and
                    # keep what was bought; its stop is sized to that quantity.
                    self._cancel(o, now, "entry fill timeout")
                elif (o.purpose is Purpose.EXIT and not o.status.terminal
                        and o.status is not OrderStatus.UNKNOWN
                        and (now - o.created_at).total_seconds() >= lim.exit_reprice_seconds):
                    # The market moved through the exit limit. Cancel; the exit
                    # intent on the position re-places it at the current price.
                    self._cancel(o, now, "exit reprice")

    def _cancel(self, o: Order, now: datetime, why: str) -> bool:
        try:
            self._call(self.broker.cancel_order, o.broker_order_id)
        except OrderRejected:
            pass   # already terminal at the broker — refresh tells us how
        except BrokerError as e:
            self.storage.risk_event(now, "CANCEL_FAILED", {"tag": o.tag, "error": str(e)},
                                    symbol=o.symbol)
            return False
        self.storage.audit(now, "engine", "order.cancel", {"tag": o.tag, "why": why})
        self._refresh(o, now)
        return True

    def _refresh(self, o: Order, now: datetime) -> None:
        try:
            if o.broker_order_id is None:
                b = self._call(self.broker.find_order_by_tag, o.tag)
                if b is None:
                    age = (now - o.created_at).total_seconds()
                    if age >= self.cfg.limits.unknown_order_grace_seconds:
                        o.status, o.updated_at = OrderStatus.CANCELLED, now
                        o.message = "not found at broker after an unknown outcome"
                        self.storage.update_order(o)
                        self.storage.audit(now, "engine", "order.unknown_resolved",
                                           {"tag": o.tag, "result": "never placed"})
                    return
                self.storage.audit(now, "engine", "order.unknown_resolved",
                                   {"tag": o.tag, "result": b.status.value})
            else:
                b = self._call(self.broker.get_order, o.broker_order_id)
        except BrokerError:
            return   # still unverified; risk keeps blocking entries meanwhile
        self._apply(o, b, now)

    def _apply(self, o: Order, b: Order, now: datetime) -> None:
        new_qty = b.filled_qty - o.filled_qty
        prev_status = o.status
        ch = 0.0
        if new_qty > 0:
            prev_value, new_value = o.avg_price * o.filled_qty, b.avg_price * b.filled_qty
            px = (new_value - prev_value) / new_qty
            o.broker_order_id = b.broker_order_id
            self.storage.record_execution(o, new_qty, px, now, self.mode.value)
            # The ledger computes charges itself (same function as the
            # backtester); it does not depend on the broker reporting them.
            dp = False
            if o.side is Side.SELL and self.cfg.product == "DELIVERY" and o.filled_qty == 0:
                dp = (o.symbol, now.date()) not in self._dp_used
                self._dp_used.add((o.symbol, now.date()))
            ch = fill_charges(o.side.value, prev_value, new_value, self.cfg.product, self.schedule,
                              dp_applies=dp)["total"]
            o.charges = round(o.charges + ch, 4)
        o.broker_order_id = b.broker_order_id
        o.status, o.filled_qty, o.avg_price = b.status, b.filled_qty, b.avg_price
        o.qty, o.price, o.trigger_price = b.qty, b.price, b.trigger_price   # broker-side modifications
        o.message = b.message or o.message
        o.updated_at = now
        self.storage.update_order(o)
        if new_qty > 0:
            self._on_fill(o, new_qty, px, ch, now)
        if o.status is OrderStatus.REJECTED and prev_status is not OrderStatus.REJECTED:
            self.storage.risk_event(now, "ORDER_REJECTED", {"tag": o.tag, "reason": o.message},
                                    symbol=o.symbol)

    def _on_fill(self, o: Order, qty: int, px: float, ch: float, now: datetime) -> None:
        p = self.storage.positions().get(o.symbol)
        if o.purpose is Purpose.ENTRY:
            if p is None:
                p = Position(o.symbol, 0, 0.0, float(o.meta["stop_loss"]), float(o.meta["target"]),
                             o.meta.get("strategy", ""), now)
            p.avg_price = (p.avg_price * p.qty + px * qty) / (p.qty + qty)
            p.qty += qty
            p.entry_qty += qty
            p.charges += ch
            p.realized_pnl -= ch          # charges are paid now, whatever the exit
            self.storage.upsert_position(p, self.mode.value)
            self._ensure_stop(p, now)
            return
        if p is None:
            self._halt("ORPHAN_FILL", f"{o.purpose.value} fill on {o.symbol} with no position", now, o.symbol)
            return
        gross = (px - p.avg_price) * qty
        p.gross_pnl += gross
        p.charges += ch
        p.realized_pnl += gross - ch
        p.exit_value += px * qty
        p.qty -= qty
        if p.qty > 0:
            self.storage.upsert_position(p, self.mode.value)
            self._ensure_stop(p, now)
            return
        reason = ("STOP_LOSS" if o.purpose is Purpose.STOP
                  else p.exit_reason or o.meta.get("reason", "EXIT"))
        self.storage.record_trade(p, now, reason, self.mode.value)
        self.storage.delete_position(p.symbol)
        self.storage.audit(now, "engine", "position.closed",
                           {"symbol": p.symbol, "gross": round(p.gross_pnl, 2),
                            "charges": round(p.charges, 2), "net": round(p.realized_pnl, 2),
                            "reason": reason})
        # Anything still resting for a flat symbol (e.g. the other leg) goes.
        for other in self.storage.active_orders():
            if other.symbol == p.symbol and other.tag != o.tag and other.side is Side.SELL:
                self._cancel(other, now, "position closed")
        self._unhalt(f"UNPROTECTED:{p.symbol}", now)

    # ── protective stops ─────────────────────────────────────────────────
    def _ensure_stop(self, p: Position, now: datetime) -> None:
        """Exactly one resting stop for exactly the open quantity."""
        if p.exit_reason:
            return   # being exited; the exit order, not a stop, is the plan now
        active = [o for o in self.storage.active_orders() if o.symbol == p.symbol]
        if any(o.purpose is Purpose.EXIT for o in active):
            return   # an exit is working; its quantity is already committed
        stops = [o for o in active if o.purpose is Purpose.STOP]
        if any(o.status is OrderStatus.UNKNOWN for o in stops):
            return   # wait for it to be resolved; do not stack a second stop
        live = [o for o in stops if not o.status.terminal]
        if live:
            s = live[0]
            want = s.filled_qty + p.qty
            if s.qty != want:
                try:
                    self._call(self.broker.modify_order, s.broker_order_id, qty=want)
                    self._refresh(s, now)
                except BrokerError as e:
                    self._halt(f"UNPROTECTED:{p.symbol}", f"stop resize failed: {e}", now, p.symbol)
                    return
            self._unhalt(f"UNPROTECTED:{p.symbol}", now)
            return
        # Round the trigger TOWARD the entry: a tighter stop can only risk less
        # than the risk engine approved, never more.
        trigger = self._price(p.symbol, p.stop_loss, "up")
        limit = self._price(p.symbol, trigger * (1 - self.cfg.limits.stop_limit_buffer_pct / 100),
                            "down")
        req = OrderRequest(p.symbol, Side.SELL, p.qty, OrderType.STOPLOSS_LIMIT, Purpose.STOP,
                           _tag("SL"), price=limit, trigger_price=trigger)
        o = self._submit(req, now, {"reason": "STOP_LOSS"})
        if o is None or o.status in (OrderStatus.REJECTED, OrderStatus.UNKNOWN):
            self._halt(f"UNPROTECTED:{p.symbol}", "protective stop could not be placed", now, p.symbol)
            return
        p = self.storage.positions().get(p.symbol)
        if p:
            p.stop_order_tag = o.tag
            self.storage.upsert_position(p, self.mode.value)
        self._unhalt(f"UNPROTECTED:{p.symbol if p else req.symbol}", now)

    # ── exits ────────────────────────────────────────────────────────────
    def _manage_positions(self, now: datetime, report: CycleReport) -> None:
        kill = self.kill.engaged
        for p in list(self.storage.positions().values()):
            if p.exit_reason:
                self._work_exit(p, now, report)
                continue
            if kill:
                self._exit(p, "EMERGENCY", now, report)
                continue
            self._ensure_stop(p, now)
            p = self.storage.positions().get(p.symbol)
            if not p:
                continue
            q = self._quote(p.symbol)
            if self.cfg.session.past_square_off(now):
                self._exit(p, "SQUARE_OFF", now, report)
            elif q and q.ltp >= p.target:
                self._exit(p, "TARGET", now, report)
            elif q and q.ltp <= p.stop_loss:
                # Trigger crossed but the stop-limit did not fill (the price
                # gapped through its limit). Chase it out instead of waiting.
                self._exit(p, "STOP_LOSS", now, report)

    def _exit(self, p: Position, reason: str, now: datetime, report: Optional[CycleReport]) -> bool:
        """Decide to exit: record the intent, free the stop's quantity, place
        the first exit order. Later cycles keep working it (_work_exit)."""
        d = self.risk.check_exit(p, self._context(p.symbol, now))
        if not d.approved:
            self._reject(report, now, p.symbol, "EXIT", d)
            return False
        # Free the quantity held by the resting stop first. If the stop filled
        # in the meantime, the refresh closes the position and we are done.
        for s in self.storage.active_orders():
            if s.symbol == p.symbol and s.purpose is Purpose.STOP:
                if not self._cancel(s, now, f"exit: {reason}"):
                    return False   # stop still protecting; try again next cycle
        p = self.storage.positions().get(p.symbol)
        if not p or p.qty < 1:
            return True
        p.exit_reason = reason
        self.storage.upsert_position(p, self.mode.value)
        self.storage.audit(now, "engine", "exit.decided", {"symbol": p.symbol, "reason": reason})
        return self._work_exit(p, now, report)

    def _work_exit(self, p: Position, now: datetime, report: Optional[CycleReport]) -> bool:
        working = [o for o in self.storage.active_orders()
                   if o.symbol == p.symbol and o.purpose is Purpose.EXIT]
        if working:
            return True    # sync_orders re-prices it once it has rested too long
        ctx = self._context(p.symbol, now)
        d = self.risk.check_exit(p, ctx)
        if not d.approved:
            self._reject(report, now, p.symbol, "EXIT", d)
            return False
        buf = self.cfg.limits.limit_buffer_pct / 100
        limit = self._price(p.symbol, ctx.quote.ltp * (1 - buf), "down")
        req = OrderRequest(p.symbol, Side.SELL, d.qty, OrderType.LIMIT, Purpose.EXIT, _tag("EX"),
                           price=limit)
        o = self._submit(req, now, {"reason": p.exit_reason})
        if o is not None and report is not None:
            report.orders.append(o)
        if o is not None and o.status is OrderStatus.UNKNOWN:
            # Cannot re-place the stop: if the exit did reach the broker the two
            # would oversell. Halt until sync resolves the exit by its tag.
            self._halt(f"UNPROTECTED:{p.symbol}", "exit order outcome unknown", now, p.symbol)
            return False
        if o is None or o.status is OrderStatus.REJECTED:
            # Exit refused: drop the intent and put the protection back. The
            # condition that triggered the exit re-fires on the next cycle.
            p = self.storage.positions().get(p.symbol)
            if p:
                p.exit_reason = None
                self.storage.upsert_position(p, self.mode.value)
                self._ensure_stop(p, now)
            return False
        return True

    # ── reconciliation ───────────────────────────────────────────────────
    def reconcile(self, now: Optional[datetime] = None) -> list[str]:
        with self._lock:
            now = now or self.clock()
            try:
                broker_pos = self._call(self.broker.positions)
            except BrokerError as e:
                self._halt("RECONCILE", f"cannot verify broker positions: {e}", now)
                return ["broker positions unavailable"]
            local = {s: p.qty for s, p in self.storage.positions().items()}
            diffs = [f"{s}: local {local.get(s, 0)} vs broker {broker_pos.get(s, 0)}"
                     for s in sorted(set(local) | set(broker_pos))
                     if local.get(s, 0) != broker_pos.get(s, 0)]
            if diffs:
                self._halt("RECONCILE", "position mismatch — " + "; ".join(diffs), now)
            else:
                self._unhalt("RECONCILE", now)
            return diffs

    # ── emergency ────────────────────────────────────────────────────────
    def emergency_stop(self, reason: str, source: str, flatten: bool = True) -> dict:
        """Engage the kill switch, cancel working entries and (optionally)
        close every position. Safe to call from any thread, any number of times."""
        with self._lock:
            now = self.clock()
            self.kill.engage(reason, source, now)
            out = {"kill_switch": True, "cancelled": [], "exited": [], "failed": []}
            if self.broker is None:
                return out
            self.sync_orders(now)
            for o in self.storage.active_orders():
                if o.purpose is Purpose.ENTRY and o.broker_order_id:
                    (out["cancelled"] if self._cancel(o, now, "emergency stop") else out["failed"]).append(o.tag)
            if flatten:
                for p in list(self.storage.positions().values()):
                    (out["exited"] if self._exit(p, "EMERGENCY", now, None) else out["failed"]).append(p.symbol)
            self.storage.audit(now, source, "emergency_stop", out)
            return out
