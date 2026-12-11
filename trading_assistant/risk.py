"""
The risk engine — the only gate in front of Broker.place_order.

It is a pure function of (signal or position, RiskContext). It holds no state
that a caller could flip, it never consults an LLM, and every check runs on
every call so a rejection lists ALL of its reasons for the audit trail.

Fail closed: anything that cannot be verified (account, price, an order's
status, broker health) is a rejection, not a warning.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from . import LIVE_TRADING_ENABLED
from .config import RiskLimits
from .costs import ChargeSchedule, value_charges
from .models import (AccountState, Action, Order, OrderStatus, Position,
                     Purpose, Quote, Signal, Mode)
from .session import MarketSession


@dataclass
class RiskContext:
    mode: Mode
    now: datetime
    watchlist: set[str]
    quote: Optional[Quote]
    account: Optional[AccountState]
    positions: dict[str, Position]
    active_orders: list[Order]
    realized_pnl_today: float
    unrealized_pnl: float
    kill_switch_engaged: bool
    broker_error_streak: int
    entry_tag: Optional[str] = None
    tag_already_used: bool = False
    halted_reason: Optional[str] = None    # e.g. reconciliation mismatch


@dataclass
class RiskDecision:
    approved: bool
    qty: int = 0
    reasons: list[str] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)
    sizing: dict = field(default_factory=dict)

    def reject(self, code: str, reason: str) -> None:
        self.approved = False
        self.codes.append(code)
        self.reasons.append(reason)


class RiskEngine:
    def __init__(self, limits: RiskLimits, session: MarketSession, product: str = "INTRADAY",
                 charges: ChargeSchedule = ChargeSchedule()):
        self.limits = limits
        self.session = session
        self.product = product
        self.charges = charges

    def _cash_qty(self, cash: float, price: float) -> int:
        """Most shares the cash can pay for INCLUDING the buy order's charges
        — no leverage, not even by the amount of the brokerage."""
        q = math.floor(max(0.0, cash) / price)
        while q > 0 and q * price + value_charges("BUY", q * price, self.product, self.charges)["total"] > cash:
            q -= 1
        return q

    # ── shared checks ────────────────────────────────────────────────────
    def _common(self, d: RiskDecision, ctx: RiskContext, symbol: str, exit_: bool = False) -> None:
        """Checks shared by entries and exits. For an exit (which reduces risk)
        broker error streaks do not block, and only an unverified order on the
        SAME symbol does — its outcome could change the quantity to sell."""
        lim = self.limits
        if ctx.mode is Mode.ANALYSIS:
            d.reject("MODE_ANALYSIS", "Analysis mode places no orders.")
        elif ctx.mode is Mode.LIVE and not LIVE_TRADING_ENABLED:
            d.reject("LIVE_DISABLED", "LIVE trading is disabled in this build.")
        if ctx.halted_reason and not exit_:
            d.reject("HALTED", f"Trading halted: {ctx.halted_reason}")
        if not self.session.is_open(ctx.now):
            d.reject("MARKET_CLOSED", "Market is closed.")
        if not exit_ and ctx.broker_error_streak >= lim.max_consecutive_broker_errors:
            d.reject("BROKER_UNHEALTHY",
                     f"{ctx.broker_error_streak} consecutive broker errors.")
        unknown = [o for o in ctx.active_orders if o.status is OrderStatus.UNKNOWN
                   and (not exit_ or o.symbol == symbol)]
        if unknown:
            d.reject("ORDER_STATE_UNVERIFIED",
                     f"{len(unknown)} order(s) with unverified status: "
                     + ", ".join(o.tag for o in unknown))
        q = ctx.quote
        if q is None or q.symbol != symbol or not (q.ltp > 0) or math.isnan(q.ltp):
            d.reject("NO_PRICE", f"No valid price for {symbol}.")
        else:
            age = (ctx.now - q.ts).total_seconds()
            if age > lim.max_price_age_seconds or age < -5:
                d.reject("STALE_PRICE", f"Price for {symbol} is {age:.0f}s old.")

    # ── entries ──────────────────────────────────────────────────────────
    def check_entry(self, signal: Signal, ctx: RiskContext) -> RiskDecision:
        lim = self.limits
        d = RiskDecision(approved=True)
        sym = signal.symbol

        if ctx.kill_switch_engaged:
            d.reject("KILL_SWITCH", "Emergency kill switch is engaged.")
        self._common(d, ctx, sym)
        if signal.action is not Action.BUY:
            d.reject("NOT_A_BUY", f"{signal.action.value} signals do not open positions (long only).")
        if sym not in ctx.watchlist:
            d.reject("NOT_IN_WATCHLIST", f"{sym} is not on the approved watchlist.")
        if not self.session.entries_allowed(ctx.now):
            d.reject("OUTSIDE_ENTRY_WINDOW", "Outside the new-entry time window.")

        acct = ctx.account
        if acct is None or not acct.verified:
            d.reject("ACCOUNT_UNVERIFIED", "Account funds could not be verified.")
        elif (ctx.now - acct.verified_at).total_seconds() > lim.max_account_age_seconds:
            d.reject("ACCOUNT_STALE", "Account funds snapshot is too old.")

        # Duplicate / averaging protection.
        if ctx.tag_already_used:
            d.reject("DUPLICATE_SIGNAL", f"An order was already placed for this signal ({ctx.entry_tag}).")
        sym_orders = [o for o in ctx.active_orders if o.symbol == sym]
        if sym_orders:
            d.reject("DUPLICATE_ORDER", f"{len(sym_orders)} active order(s) already exist for {sym}.")
        if sym in ctx.positions:
            d.reject("NO_AVERAGING", f"Already holding {sym}; adding to positions is not allowed.")

        if len(ctx.positions) >= lim.max_positions:
            d.reject("MAX_POSITIONS", f"Position limit {lim.max_positions} reached.")

        day_pnl = ctx.realized_pnl_today + ctx.unrealized_pnl
        if day_pnl <= -lim.max_daily_loss:
            d.reject("DAILY_LOSS_LIMIT", f"Daily loss {day_pnl:.2f} hit the limit {lim.max_daily_loss:.2f}.")

        stop = signal.stop_loss
        if stop is None or signal.target is None:
            d.reject("NO_STOP", "Signal has no stop-loss/target.")
        if not d.approved:
            return d

        ltp = ctx.quote.ltp
        # Size on the worst price the marketable limit could fill at.
        worst = ltp * (1 + lim.limit_buffer_pct / 100)
        drift = abs(ltp - signal.entry) / signal.entry * 100
        if drift > lim.max_signal_drift_pct:
            d.reject("SIGNAL_DRIFT", f"Price moved {drift:.2f}% from the signal entry.")
        if stop >= ltp:
            d.reject("STOP_ABOVE_PRICE", f"Stop {stop} is not below price {ltp}.")
        if not d.approved:
            return d

        # ── sizing: the smallest of every independent cap ───────────────
        risk_per_share = worst - stop
        open_risk = sum(max(0.0, (p.avg_price - p.stop_loss) * p.qty) for p in ctx.positions.values())
        # Worst case if every open stop and this one are hit must stay within the daily limit.
        loss_budget = lim.max_daily_loss + min(0.0, day_pnl) - open_risk
        risk_budget = min(lim.max_risk_per_trade, loss_budget)
        deployed = sum(p.avg_price * p.qty for p in ctx.positions.values())
        deployed += sum((o.qty - o.filled_qty) * (o.price or worst) for o in ctx.active_orders
                        if o.purpose is Purpose.ENTRY)
        alloc_budget = lim.total_capital * lim.max_capital_allocation_pct / 100 - deployed
        # No leverage: never commit more than the cash on hand, and cash already
        # committed to working buy orders (with their charges) is not counted twice.
        pending_buys = sum((o.qty - o.filled_qty) * (o.price or worst) for o in ctx.active_orders
                           if o.purpose is Purpose.ENTRY)
        cash = acct.available_cash - pending_buys
        if pending_buys > 0:
            cash -= value_charges("BUY", pending_buys, self.product, self.charges)["total"]

        caps = {
            "risk": math.floor(max(0.0, risk_budget) / risk_per_share),
            "allocation": math.floor(max(0.0, alloc_budget) / worst),
            "cash": self._cash_qty(cash, worst),
            "max_order_qty": lim.max_order_qty,
        }
        qty = min(caps.values())
        d.sizing = {"caps": caps, "risk_per_share": round(risk_per_share, 4),
                    "loss_budget": round(loss_budget, 2), "alloc_budget": round(alloc_budget, 2)}
        if qty < 1:
            binding = min(caps, key=caps.get)
            d.reject("QTY_ZERO", f"Permitted quantity is zero (binding limit: {binding}).")
            return d
        d.qty = int(qty)
        return d

    # ── exits ────────────────────────────────────────────────────────────
    def check_exit(self, position: Position, ctx: RiskContext) -> RiskDecision:
        """Exits reduce risk, so the kill switch and P&L limits do NOT block
        them — but the market must be open, a price must be fresh, and there
        must not already be an exit in flight for this symbol."""
        d = RiskDecision(approved=True)
        self._common(d, ctx, position.symbol, exit_=True)
        pending_exit = [o for o in ctx.active_orders
                        if o.symbol == position.symbol and o.purpose is Purpose.EXIT]
        if pending_exit:
            d.reject("DUPLICATE_EXIT", f"An exit order for {position.symbol} is already working.")
        if position.qty < 1:
            d.reject("NO_QTY", "Nothing to exit.")
        if d.approved:
            d.qty = position.qty
        return d
