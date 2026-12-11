"""
Walk-forward validation and a single out-of-sample holdout.

Folds are cut on whole trading days. For each fold:
  1. every parameter set in a SMALL grid is backtested on the training days;
  2. the best by the objective is chosen — using training data only;
  3. that one set is run on the following test days, which the selection
     never saw (earlier bars are passed only as indicator warm-up).
Only the test-day ("out-of-sample", OOS) trades are pooled into the headline
numbers. In-sample figures are reported alongside to show the degradation —
a large gap between them is the signature of overfitting.

Guards against overfitting:
  * grid size is capped (GRID_LIMIT) — more combinations means more chances
    to fit noise;
  * a parameter set must produce MIN_TRAIN_TRADES on the training days to be
    eligible; otherwise the first grid entry (the defaults) is kept;
  * ties keep the earlier grid entry, so the defaults win unless something
    is genuinely better;
  * parameter stability across folds is reported.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import Optional

from .backtest import BacktestConfig, BTTrade, run_backtest
from .metrics import compute_metrics
from .models import Candle
from .session import IST

GRID_LIMIT = 16
MIN_TRAIN_TRADES = 10


class OverfitGuardError(ValueError):
    pass


@dataclass
class Fold:
    index: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date
    chosen_params: dict
    selection_reason: str
    train_metrics: dict
    test_metrics: dict
    test_trades: list[BTTrade]
    test_signals: list[dict]
    candidates: list[dict] = field(default_factory=list)


@dataclass
class WalkForwardResult:
    base: BacktestConfig
    grid: list[dict]
    folds: list[Fold]
    oos_metrics: dict
    is_metrics_mean: dict
    degradation: dict
    param_stability: dict
    symbols: list[str]
    data_fingerprint: str
    label: str = ("HYPOTHETICAL WALK-FORWARD BACKTEST — out-of-sample on historical data; "
                  "not live or paper performance.")


def _days(data: dict[str, list[Candle]]) -> list[date]:
    return sorted({c.ts.date() for cs in data.values() for c in cs})


def _until(data, last_day: date) -> dict[str, list[Candle]]:
    return {s: [c for c in cs if c.ts.date() <= last_day] for s, cs in data.items()}


def _start_ts(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), IST)


def score(m: dict, min_trades: int = MIN_TRAIN_TRADES) -> float:
    """Profit factor, net of costs; ineligible below the trade minimum."""
    if m["trades"] < min_trades:
        return -math.inf
    pf = m["profit_factor"]
    return pf if pf is not None else (math.inf if m["net_pnl"] > 0 else -math.inf)


def make_folds(days: list[date], train_days: int, test_days: int,
               step_days: Optional[int] = None) -> list[tuple[list[date], list[date]]]:
    step = step_days or test_days
    out, start = [], 0
    while start + train_days + test_days <= len(days):
        out.append((days[start:start + train_days], days[start + train_days:start + train_days + test_days]))
        start += step
    return out


def walk_forward(data: dict[str, list[Candle]], base: BacktestConfig, grid: list[dict],
                 train_days: int, test_days: int, step_days: Optional[int] = None,
                 min_train_trades: int = MIN_TRAIN_TRADES) -> WalkForwardResult:
    from .backtest import fingerprint
    grid = grid or [{}]
    if len(grid) > GRID_LIMIT:
        raise OverfitGuardError(f"grid has {len(grid)} parameter sets; the limit is {GRID_LIMIT}")
    folds_def = make_folds(_days(data), train_days, test_days, step_days)
    if not folds_def:
        raise ValueError("not enough trading days for even one fold")
    folds: list[Fold] = []
    for k, (train, test) in enumerate(folds_def):
        train_data = _until(data, train[-1])
        cands = []
        for params in grid:
            r = run_backtest(train_data, replace(base, params=params), trade_start=_start_ts(train[0]))
            cands.append({"params": params, "score": score(r.metrics, min_train_trades), "metrics": r.metrics})
        best_i = 0
        for i, c in enumerate(cands):
            if c["score"] > cands[best_i]["score"]:   # strict: ties keep the earlier (default) entry
                best_i = i
        best = cands[best_i]
        reason = ("best training profit factor" if best["score"] > -math.inf else
                  f"no parameter set reached {min_train_trades} training trades; kept defaults")
        test_data = _until(data, test[-1])
        oos = run_backtest(test_data, replace(base, params=best["params"]), trade_start=_start_ts(test[0]))
        folds.append(Fold(k, train[0], train[-1], test[0], test[-1], best["params"], reason,
                          best["metrics"], oos.metrics, oos.trades, oos.signals,
                          [{"params": c["params"], "score": c["score"] if c["score"] > -math.inf else None,
                            "trades": c["metrics"]["trades"]} for c in cands]))

    oos_trades = sorted((t for f in folds for t in f.test_trades), key=lambda t: t.exit_ts)
    eq, v = [], base.initial_capital
    for t in oos_trades:                       # closed-trade equity across all OOS folds
        v += t.net_pnl
        eq.append((t.exit_ts, round(v, 2)))
    oos_metrics = compute_metrics(oos_trades, eq, base.initial_capital)
    oos_metrics["equity_basis"] = "closed-trade equity, OOS folds chained"

    def _mean(key):
        vals = [f.train_metrics[key] for f in folds if f.train_metrics.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else None
    is_mean = {k: _mean(k) for k in ("win_rate", "profit_factor", "expectancy_per_trade", "return_pct")}
    deg = {}
    for k in ("win_rate", "profit_factor", "expectancy_per_trade"):
        a, b = is_mean.get(k), oos_metrics.get(k)
        deg[k] = {"in_sample_mean": a, "out_of_sample": b}
    chosen = [tuple(sorted(f.chosen_params.items())) for f in folds]
    stability = {"folds": len(folds), "distinct_param_sets_chosen": len(set(chosen)),
                 "defaults_kept": sum(1 for f in folds if f.chosen_params == grid[0])}
    return WalkForwardResult(base, grid, folds, oos_metrics, is_mean, deg, stability,
                             sorted(data), fingerprint(data))


def holdout(data: dict[str, list[Candle]], base: BacktestConfig, grid: list[dict],
            train_fraction: float = 0.7, min_train_trades: int = MIN_TRAIN_TRADES) -> WalkForwardResult:
    """One train/test split: choose on the first part, test once on the rest."""
    days = _days(data)
    n_train = int(len(days) * train_fraction)
    return walk_forward(data, base, grid, train_days=n_train, test_days=len(days) - n_train,
                        min_train_trades=min_train_trades)
