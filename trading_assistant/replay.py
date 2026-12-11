"""
Replay a candle file through the REAL ExecutionEngine and PaperBroker in
ANALYSIS or PAPER mode — no Angel One, no credentials, no network.

Each bar is delivered as the same price path the backtester assumes, so the
two produce the same trades on the same candles:

  1. OPEN   — orders decided at the previous close match at the open
              (PaperBroker.defer_new). An entry the open ran past is
              cancelled (= the backtester's "missed entry"); an exit the open
              gapped past is re-priced at the open.
  2. TOUCH  — for a held symbol: if the bar's low reached the stop trigger,
              the price min(open, trigger) is sent (the resting stop order
              fills); otherwise if the high reached the target, the price
              max(open, target) is sent and the engine exits. Stop first,
              exactly like the backtester's conservative rule.
  3. CLOSE  — the close price; square-off at the bar ending at the
              square-off time; then the strategy runs on the closed bars and
              any new orders are held for the next open.

Between price points the engine runs tick() (manage-only). Charges come from
the shared cost model. Results go to their own database by default.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from .backtest import INTERVAL_MINUTES
from .broker.paper import PaperBroker
from .config import RiskLimits, TradingConfig
from .costs import ChargeSchedule
from .execution import ExecutionEngine
from .models import Candle, Mode, Purpose
from .storage import Storage, default_db_path
from .strategies import make_strategy


def default_replay_db() -> Path:
    return default_db_path().with_name("trading_replay.db")


class _Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def replay(data: dict[str, list[Candle]], mode: Mode, storage: Storage, *,
           interval: str = "FIFTEEN_MINUTE", strategy: str = "ema9_21_rsi_breakout",
           params: Optional[dict] = None, starting_cash: float = 100_000.0,
           limits: Optional[RiskLimits] = None, slippage_bps: float = 5.0, tick_size: float = 0.05,
           charges: ChargeSchedule = ChargeSchedule(), tick_sizes: Optional[dict] = None) -> dict:
    if mode not in (Mode.ANALYSIS, Mode.PAPER):
        raise ValueError("replay supports ANALYSIS and PAPER only")
    if INTERVAL_MINUTES[interval] >= 1440:
        raise ValueError("replay drives the intraday engine; use the backtester for daily bars")
    if storage.orders(1) or storage.positions() or storage.recent_signals(1):
        raise ValueError(f"{storage.path} already has trading activity; replay needs a fresh database")
    bar = timedelta(minutes=INTERVAL_MINUTES[interval])
    stamps = sorted({c.ts for cs in data.values() for c in cs})
    if not stamps:
        raise ValueError("no candles")
    clock = _Clock(stamps[0])
    broker = (PaperBroker(starting_cash, clock, slippage_bps=slippage_bps, charges=charges)
              if mode is Mode.PAPER else None)
    lim = replace(limits or RiskLimits(), total_capital=starting_cash,
                  # one price point later = "not filled at the open"
                  entry_fill_timeout_seconds=1.0, exit_reprice_seconds=1.0)
    cfg = TradingConfig(mode=mode, watchlist=list(data), limits=lim)
    eng = ExecutionEngine(cfg, storage, broker, clock=clock, strategy=make_strategy(strategy, params),
                          tick_size=lambda s: (tick_sizes or {}).get(s, tick_size), charges=charges)
    sim = {"t": 0.0}                       # order throttle runs on simulated time, never sleeps
    eng._mono = lambda: sim["t"]
    eng._sleep = lambda d: sim.__setitem__("t", sim["t"] + d)

    by_ts: dict[datetime, dict[str, int]] = {}
    for s, cs in data.items():
        for i, c in enumerate(cs):
            by_ts.setdefault(c.ts, {})[s] = i
    actions = {"BUY": 0, "SELL": 0, "HOLD": 0}
    rejections = 0

    def point(t: datetime) -> None:
        clock.t = t
        sim["t"] = t.timestamp()

    for ts in stamps:
        bars = {s: data[s][i] for s, i in sorted(by_ts[ts].items())}
        if broker:
            # 1. OPEN
            point(ts + timedelta(seconds=1))
            for s, c in bars.items():
                broker.set_price(s, c.open, clock.t)
            eng.tick()
            # 2. TOUCH
            point(ts + timedelta(seconds=2))
            touched = False
            positions = storage.positions()
            stops = {o.symbol: o for o in storage.active_orders() if o.purpose is Purpose.STOP}
            for s, c in bars.items():
                p = positions.get(s)
                if p is None:
                    continue
                stop = stops.get(s)
                if stop is not None and c.low <= stop.trigger_price:
                    broker.set_price(s, min(c.open, stop.trigger_price), clock.t)
                    touched = True
                elif c.high >= p.target:
                    broker.set_price(s, max(c.open, p.target), clock.t)
                    touched = True
            if touched:
                eng.tick()
        # 3. CLOSE
        point(ts + bar)
        if broker:
            for s, c in bars.items():
                broker.set_price(s, c.close, clock.t)
            eng.tick()
            broker.defer_new = True
        windows = {s: data[s][max(0, i - 299):i + 1] for s, i in by_ts[ts].items()}
        rep = eng.run_cycle(windows)
        if broker:
            broker.defer_new = False
        for sig in rep.signals:
            actions[sig.action.value] += 1
        rejections += len(rep.rejections)

    pnl = storage.pnl_summary()
    return {"mode": mode.value, "bars": len(stamps), "symbols": sorted(data),
            "signals": actions, "entry_or_exit_rejections": rejections,
            "orders": len(storage.orders(100_000)), "closed_trades": pnl["closed_trades"],
            "open_positions": len(storage.positions()),
            "gross_pnl": pnl["gross_pnl"], "charges": pnl["charges"], "net_pnl": pnl["net_pnl"],
            "cash": round(broker.cash, 2) if broker else None,
            "broker_charges": round(broker.total_charges, 2) if broker else None,
            "real_broker_orders": 0}
