"""
Paper-vs-backtest parity check: run the backtester and the engine replay on
identical candles, strategy, capital, limits, slippage, ticks and charges,
and compare every closed trade.

Trades the backtester force-closes at the end of the data (END_OF_DATA) have
no paper counterpart — the replay leaves them open — and are compared as
open positions instead.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Optional

from .backtest import BacktestConfig, run_backtest
from .config import RiskLimits
from .costs import ChargeSchedule, SlippageModel
from .models import Candle, Mode
from .replay import replay
from .storage import Storage


def compare(data: dict[str, list[Candle]], storage: Storage, *, strategy: str = "ema9_21_rsi_breakout",
            params: Optional[dict] = None, interval: str = "FIFTEEN_MINUTE", capital: float = 100_000.0,
            limits: Optional[RiskLimits] = None, slippage_bps: float = 5.0, tick_size: float = 0.05,
            tolerance: float = 0.01, tick_sizes: Optional[dict] = None) -> dict:
    lim = replace(limits or RiskLimits(), total_capital=capital)
    sched = ChargeSchedule()
    bt = run_backtest(data, BacktestConfig(strategy=strategy, params=params or {}, interval=interval,
                                           initial_capital=capital, limits=lim, charges=sched,
                                           slippage=SlippageModel(bps=slippage_bps), tick_size=tick_size,
                                           tick_sizes=tick_sizes or {}))
    rp = replay(data, Mode.PAPER, storage, interval=interval, strategy=strategy, params=params,
                starting_cash=capital, limits=lim, slippage_bps=slippage_bps, tick_size=tick_size,
                charges=sched, tick_sizes=tick_sizes)

    bt_closed = [t for t in bt.trades if t.exit_reason != "END_OF_DATA"]
    bt_open = sorted(t.symbol for t in bt.trades if t.exit_reason == "END_OF_DATA")
    pp = storage.trades(100_000)
    # Pair trades by (symbol, entry bar) — two trades can close in the same
    # bar at different price points, so exit order is not a stable key.
    key_bt = {(t.symbol, t.entry_ts.isoformat()[:16]): t for t in bt_closed}
    key_pp = {(t["symbol"], t["opened_at"][:16]): t for t in pp}
    rows, mismatches = [], []
    for n, k in enumerate(sorted(set(key_bt) | set(key_pp), key=lambda k: (k[1], k[0])), 1):
        b, p = key_bt.get(k), key_pp.get(k)
        row = {"n": n, "symbol": k[0], "entry_bar": k[1],
               "bt": None if b is None else {"qty": b.qty, "entry": b.entry_price, "exit": b.exit_price,
                                             "reason": b.exit_reason, "gross": b.gross_pnl,
                                             "charges": b.charges, "net": b.net_pnl},
               "paper": None if p is None else {"qty": p["qty"], "entry": p["entry_price"],
                                                "exit": p["exit_price"], "reason": p["exit_reason"],
                                                "gross": p["gross_pnl"], "charges": p["charges"],
                                                "net": p["pnl"]}}
        problems = []
        if b is None or p is None:
            problems.append("trade present on one side only")
        else:
            if b.qty != p["qty"]:
                problems.append("qty")
            if b.exit_reason != p["exit_reason"]:
                problems.append("exit reason")
            for key, bv, pv in (("entry", b.entry_price, p["entry_price"]), ("exit", b.exit_price, p["exit_price"]),
                                ("gross", b.gross_pnl, p["gross_pnl"]), ("charges", b.charges, p["charges"]),
                                ("net", b.net_pnl, p["pnl"])):
                if abs(bv - pv) > tolerance:
                    problems.append(f"{key} {bv} vs {pv}")
        row["problems"] = problems
        rows.append(row)
        if problems:
            mismatches.append(row)
    paper_open = sorted(storage.positions())

    def tot(key_bt, key_pp):
        return round(sum(getattr(t, key_bt) for t in bt_closed), 2), round(sum(t[key_pp] for t in pp), 2)
    return {
        "strategy": strategy, "symbols": sorted(data), "bars": rp["bars"],
        "backtest_closed_trades": len(bt_closed), "paper_closed_trades": len(pp),
        "gross": tot("gross_pnl", "gross_pnl"), "charges": tot("charges", "charges"),
        "net": tot("net_pnl", "pnl"),
        "open_at_end": {"backtest": bt_open, "paper": paper_open},
        "missed_entries_backtest": bt.missed_entries,
        "paper_cash": rp["cash"], "paper_broker_charges": rp["broker_charges"],
        "mismatches": mismatches, "rows": rows,
        "identical": not mismatches and bt_open == paper_open,
    }
