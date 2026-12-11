"""
Bar-by-bar backtester. HYPOTHETICAL RESULTS — not live performance.

It reuses the live code wherever the live code makes a decision:
  * signals:  the same strategy objects (strategies.py), same fixed window;
  * sizing and every risk limit: the same RiskEngine.check_entry, fed a
    RiskContext built from simulated cash, positions and day P&L;
  * order types: marketable LIMIT entries/exits, stop-loss exits — the
    compliant set the paper/live engine uses.

No look-ahead, by construction:
  * the strategy at bar i is given candles[..i] only (closed bars);
  * an order decided at bar i's close fills at bar i+1's OPEN, or not at all
    if the open is beyond the marketable limit;
  * size is capped by bar i's volume — bar i+1's volume is not yet known;
  * inside a bar we cannot know whether the high or the low came first, so
    if both the stop and the target were touched the STOP is assumed;
  * a gap through a stop fills at the open, never at the stop price;
  * the end of the session is known from the clock, not from peeking at
    whether another bar exists: the position is squared off at the close of
    the bar that ends at the square-off time (that close IS the price at
    that moment, and the bar has finished by then).
"""
from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from .config import RiskLimits
from .costs import ChargeSchedule, SlippageModel, order_charges
from .metrics import compute_metrics
from .models import (AccountState, Action, Candle, Mode, Order, OrderStatus,
                     OrderType, Position, Purpose, Quote, Side, Signal, tick_round)
from .risk import RiskContext, RiskEngine
from .session import MarketSession
from .strategies import make_strategy, strategy_params

LABEL = "HYPOTHETICAL BACKTEST — simulated on historical data, not live or paper performance."

INTERVAL_MINUTES = {"ONE_MINUTE": 1, "THREE_MINUTE": 3, "FIVE_MINUTE": 5, "TEN_MINUTE": 10,
                    "FIFTEEN_MINUTE": 15, "THIRTY_MINUTE": 30, "ONE_HOUR": 60, "ONE_DAY": 1440}


class AlwaysOpenSession(MarketSession):
    """For daily bars: every bar in the data is a trading day by definition."""

    def is_open(self, now):
        return True

    def entries_allowed(self, now):
        return True

    def past_square_off(self, now):
        return False


@dataclass
class BacktestConfig:
    strategy: str = "ema9_21_rsi_breakout"
    params: dict = field(default_factory=dict)
    interval: str = "FIFTEEN_MINUTE"
    product: str = "INTRADAY"                 # INTRADAY (square-off daily) or DELIVERY
    initial_capital: float = 100_000.0
    limits: RiskLimits = field(default_factory=RiskLimits)
    session: MarketSession = field(default_factory=MarketSession)
    charges: ChargeSchedule = field(default_factory=ChargeSchedule)
    slippage: SlippageModel = field(default_factory=SlippageModel)
    tick_size: float = 0.05                   # fallback tick (the engine's default)
    tick_sizes: dict = field(default_factory=dict)   # per-symbol ticks, e.g. from the instrument master

    def __post_init__(self):
        if self.interval not in INTERVAL_MINUTES:
            raise ValueError(f"unknown interval {self.interval}")
        if self.product not in ("INTRADAY", "DELIVERY"):
            raise ValueError("product must be INTRADAY or DELIVERY")
        if self.product == "INTRADAY" and INTERVAL_MINUTES[self.interval] >= 1440:
            raise ValueError("daily bars cannot be traded intraday; use DELIVERY")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["session"] = asdict(self.session)
        return d


@dataclass
class BTTrade:
    symbol: str
    entry_ts: datetime
    exit_ts: datetime
    qty: int
    entry_price: float
    exit_price: float
    stop: float
    target: float
    gross_pnl: float
    charges: float
    net_pnl: float
    exit_reason: str
    bars_held: int
    entry_reason: str

    @property
    def r_multiple(self) -> Optional[float]:
        risk = (self.entry_price - self.stop) * self.qty
        return round(self.net_pnl / risk, 3) if risk > 0 else None

    @property
    def planned_rr(self) -> Optional[float]:
        risk = self.entry_price - self.stop
        return round((self.target - self.entry_price) / risk, 3) if risk > 0 else None


@dataclass
class BacktestResult:
    config: BacktestConfig
    symbols: list[str]
    data_start: Optional[datetime]
    data_end: Optional[datetime]
    trade_start: Optional[datetime]
    trades: list[BTTrade]
    equity: list[tuple[datetime, float]]
    signals: list[dict]
    signal_counts: dict
    missed_entries: int
    metrics: dict
    data_fingerprint: str
    params: dict
    label: str = LABEL


def fingerprint(data: dict[str, list[Candle]]) -> str:
    h = hashlib.sha256()
    for sym in sorted(data):
        h.update(sym.encode())
        for c in data[sym]:
            h.update(f"{c.ts.isoformat()}|{c.open}|{c.high}|{c.low}|{c.close}|{c.volume}".encode())
    return h.hexdigest()[:16]


@dataclass
class _Open:
    qty: int
    entry_price: float
    stop: float          # the strategy's stop (what risk reasons about)
    trigger: float       # the stop order's trigger: stop snapped UP to the tick, as the engine sends it
    target: float
    entry_ts: datetime
    entry_bar: int
    entry_charges: float
    reason: str


def run_backtest(data: dict[str, list[Candle]], cfg: BacktestConfig,
                 trade_start: Optional[datetime] = None, strategy=None,
                 on_evaluate: Optional[Callable[[str, list[Candle]], None]] = None) -> BacktestResult:
    """`trade_start`: bars before it are warm-up only (indicators see them,
    no orders are placed). Used by walk-forward to test a fold on unseen bars
    while still giving the indicators their history."""
    strat = strategy or make_strategy(cfg.strategy, cfg.params)
    window = getattr(strat.p, "window", 300)
    bar_len = timedelta(minutes=INTERVAL_MINUTES[cfg.interval])
    daily = INTERVAL_MINUTES[cfg.interval] >= 1440
    session = AlwaysOpenSession() if daily else cfg.session
    limits = replace(cfg.limits, total_capital=cfg.initial_capital)
    risk = RiskEngine(limits, session, cfg.product, cfg.charges)
    slip, sched, product = cfg.slippage, cfg.charges, cfg.product
    buf = limits.limit_buffer_pct / 100
    part = limits.max_bar_volume_participation
    def up(px: float, sym: str) -> float:
        return tick_round(px, cfg.tick_sizes.get(sym, cfg.tick_size), "up")

    cash = cfg.initial_capital
    open_pos: dict[str, _Open] = {}
    pending_entry: dict[str, tuple[Signal, int, float]] = {}
    pending_exit: dict[str, str] = {}
    last_close: dict[str, float] = {}
    realized_by_day: dict[date, float] = defaultdict(float)
    dp_used: set[tuple[str, date]] = set()
    trades: list[BTTrade] = []
    signals: list[dict] = []
    counts = {"BUY": 0, "SELL": 0, "HOLD": 0}
    missed = 0
    equity: list[tuple[datetime, float]] = []

    def sell_charges(sym: str, qty: int, px: float, ts: datetime) -> float:
        # DP charge: once per scrip per day, on delivery sells only.
        dp = product == "DELIVERY" and (sym, ts.date()) not in dp_used
        if dp:
            dp_used.add((sym, ts.date()))
        return order_charges("SELL", qty, px, product, sched, dp_applies=dp)["total"]

    def close(sym: str, px: float, ts: datetime, why: str, bar_i: int) -> None:
        nonlocal cash
        p = open_pos.pop(sym)
        fill = slip.sell(px)
        ch = sell_charges(sym, p.qty, fill, ts)
        cash += p.qty * fill - ch
        gross = (fill - p.entry_price) * p.qty
        net = gross - p.entry_charges - ch
        realized_by_day[ts.date()] += gross - ch        # entry charges were booked at entry
        g, chg = round(gross, 2), round(p.entry_charges + ch, 2)
        # net from the rounded parts (same rule as the paper ledger): gross − charges = net exactly
        trades.append(BTTrade(sym, p.entry_ts, ts, p.qty, round(p.entry_price, 4), round(fill, 4),
                              p.stop, p.target, g, chg, round(g - chg, 2), why, bar_i - p.entry_bar, p.reason))

    groups: dict[datetime, list[tuple[str, int]]] = defaultdict(list)
    for sym, cs in data.items():
        for i, c in enumerate(cs):
            groups[c.ts].append((sym, i))

    # Every timestamp is processed in two phases, like the live engine at a
    # bar boundary: first every symbol's fills and position management, then
    # every symbol's decision on the closed bar.
    for ts in sorted(groups):
        items = sorted(groups[ts])
        # ── phase A: executions ─────────────────────────────────────────
        for sym, i in items:
            c = data[sym][i]
            # orders decided at the previous bar's close fill at this open
            if sym in pending_exit and sym in open_pos:
                close(sym, c.open, ts, pending_exit.pop(sym), i)
            pending_exit.pop(sym, None)

            if sym in pending_entry:
                sig, qty, limit = pending_entry.pop(sym)
                if c.open > limit:
                    missed += 1                                # the market ran past our limit
                else:
                    fill = min(slip.buy(c.open), limit)
                    ch = order_charges("BUY", qty, fill, product, sched)["total"]
                    if qty * fill + ch > cash:                 # no leverage, ever
                        qty = int((cash - ch) // fill)
                        ch = order_charges("BUY", qty, fill, product, sched)["total"] if qty > 0 else 0
                    if qty > 0:
                        cash -= qty * fill + ch
                        realized_by_day[ts.date()] -= ch       # charges are paid at the fill
                        open_pos[sym] = _Open(qty, fill, sig.stop_loss, up(sig.stop_loss, sym), sig.target,
                                              ts, i, ch, sig.reason)

            # manage an open position through this bar
            p = open_pos.get(sym)
            if p is not None and not daily and p.entry_ts.date() != ts.date():
                close(sym, c.open, ts, "OVERNIGHT_GAP", i)     # missing session-end bars
                p = None
            if p is not None and not daily and session.past_square_off(ts):
                close(sym, c.open, ts, "SQUARE_OFF", i)        # bar starts after square-off
                p = None
            if p is not None:
                if c.low <= p.trigger:                         # stop first: conservative
                    close(sym, min(c.open, p.trigger), ts, "STOP_LOSS", i)
                elif c.high >= p.target:
                    close(sym, max(c.open, p.target), ts, "TARGET", i)
                elif not daily and session.past_square_off(ts + bar_len):
                    close(sym, c.close, ts + bar_len, "SQUARE_OFF", i)
            last_close[sym] = c.close

        # ── phase B: decisions on closed bars only ──────────────────────
        now = ts if daily else ts + bar_len
        tradable = trade_start is None or ts >= trade_start
        for sym, i in items:
            c = data[sym][i]
            hist = data[sym][max(0, i + 1 - window):i + 1]
            if on_evaluate:
                on_evaluate(sym, hist)
            sig = strat.evaluate(sym, hist)
            counts[sig.action.value] += 1
            # SELL means "exit longs"; it is only an event when there is a long.
            if tradable and (sig.action is Action.BUY or (sig.action is Action.SELL and sym in open_pos)):
                signals.append({"ts": ts, "symbol": sym, "action": sig.action.value, "entry": sig.entry,
                                "stop": sig.stop_loss, "target": sig.target, "rr": sig.risk_reward,
                                "reason": sig.reason})
            if tradable and sig.action is Action.SELL and sym in open_pos:
                pending_exit[sym] = "SELL_SIGNAL"
            elif tradable and sig.action is Action.BUY and sym not in open_pos and sym not in pending_entry:
                positions = {s: Position(s, o.qty, o.entry_price, o.stop, o.target, strat.name, o.entry_ts,
                                         entry_qty=o.qty) for s, o in open_pos.items()}
                pend = [Order(f"BT-{s}", s, Side.BUY, q, OrderType.LIMIT, Purpose.ENTRY, OrderStatus.OPEN,
                              price=lim) for s, (_, q, lim) in pending_entry.items()]
                unreal = sum((last_close.get(s, o.entry_price) - o.entry_price) * o.qty
                             for s, o in open_pos.items())
                ctx = RiskContext(mode=Mode.PAPER, now=now, watchlist=set(data),
                                  quote=Quote(sym, c.close, now), account=AccountState(cash, True, now),
                                  positions=positions, active_orders=pend,
                                  realized_pnl_today=realized_by_day[now.date()], unrealized_pnl=unreal,
                                  kill_switch_engaged=False, broker_error_streak=0)
                d = risk.check_entry(sig, ctx)
                if d.approved:
                    qty = min(d.qty, math.floor(c.volume * part))
                    if qty >= 1:
                        pending_entry[sym] = (sig, qty, up(c.close * (1 + buf), sym))

        mtm = sum(o.qty * last_close.get(s, o.entry_price) for s, o in open_pos.items())
        equity.append((ts, round(cash + mtm, 2)))

    # Close anything still open at the last known price — labelled as such.
    for sym in list(open_pos):
        last = data[sym][-1]
        close(sym, last.close, last.ts, "END_OF_DATA", len(data[sym]) - 1)
    if equity:
        equity[-1] = (equity[-1][0], round(cash, 2))

    all_ts = [c.ts for cs in data.values() for c in cs]
    return BacktestResult(
        config=cfg, symbols=sorted(data), data_start=min(all_ts) if all_ts else None,
        data_end=max(all_ts) if all_ts else None, trade_start=trade_start, trades=trades,
        equity=equity, signals=signals, signal_counts=counts, missed_entries=missed,
        metrics=compute_metrics(trades, equity, cfg.initial_capital),
        data_fingerprint=fingerprint(data), params=strategy_params(strat))
