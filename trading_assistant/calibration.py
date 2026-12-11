"""
The only place a signal may get a `confidence` value.

It is the OUT-OF-SAMPLE win rate of the same strategy on the same interval
from the most recent stored walk-forward run — and only when that run has at
least MIN_CALIBRATION_TRADES out-of-sample trades. Otherwise confidence stays
None. It is a historical frequency with a stated interval and sample size,
not a probability that this trade will be profitable, and nothing in risk or
execution reads it.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Optional

from .models import Signal
from .storage import Storage

MIN_CALIBRATION_TRADES = 30


def calibration_for(storage: Storage, strategy: str, interval: str) -> Optional[dict]:
    run = storage.latest_backtest(kind="walk_forward", strategy=strategy, interval=interval)
    if not run:
        return None
    m = run["metrics"]
    n = m.get("trades") or 0
    if n < MIN_CALIBRATION_TRADES or m.get("win_rate") is None:
        return None
    return {"oos_win_rate": m["win_rate"], "win_rate_95ci": m.get("win_rate_95ci"), "oos_trades": n,
            "oos_profit_factor": m.get("profit_factor"), "run_id": run["id"],
            "data_end": run["data_end"], "symbols": run["symbols"],
            "meaning": ("historical out-of-sample win rate of this strategy on this interval "
                        "(hypothetical backtest); not a probability of profit for this trade")}


def attach_calibration(signal: Signal, storage: Storage, interval: str) -> Signal:
    """Return a copy of the signal with confidence set from calibration, or
    unchanged (confidence None) when no adequate calibration exists."""
    cal = calibration_for(storage, signal.strategy, interval)
    if cal is None:
        return signal
    return replace(signal, confidence=cal["oos_win_rate"],
                   indicators={**signal.indicators, "confidence_basis": cal})
