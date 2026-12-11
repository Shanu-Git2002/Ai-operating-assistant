"""
Strategy registry: the original EMA/RSI breakout plus three simpler,
independent rule sets built from the same indicators.

Every strategy is deterministic, long-only (SELL = exit longs), looks only at
the candles it is given (closed bars), trims them to a fixed window, and
returns a Signal whose `reason` lists the rule matches. None of them sets
`confidence`; calibration.py may, from out-of-sample history only.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields, is_dataclass
from typing import Sequence

from . import indicators as ind
from .config import StrategyParams
from .models import Action, Candle, Signal
from .strategy import EmaRsiBreakoutStrategy


def _hold(symbol, name, candles, reason, snap=None) -> Signal:
    last = candles[-1] if candles else None
    return Signal(symbol, Action.HOLD, round(last.close, 2) if last else 0.0, None, None, None,
                  name, last.ts if last else None, reason, None, snap or {})


def _long(symbol, name, cur, entry, stop, rr, reason, snap) -> Signal:
    risk = entry - stop
    return Signal(symbol, Action.BUY, round(entry, 2), round(stop, 2), round(entry + rr * risk, 2),
                  round(rr, 2), name, cur.ts, reason, None, snap)


def _exit(symbol, name, cur, entry, atr, rr, reason, snap) -> Signal:
    stop = entry + 1.5 * atr
    return Signal(symbol, Action.SELL, round(entry, 2), round(stop, 2),
                  round(entry - rr * (stop - entry), 2), round(rr, 2), name, cur.ts, reason, None, snap)


@dataclass
class CrossoverParams:
    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    rsi_min: float = 50.0
    rsi_max: float = 70.0
    atr_period: int = 14
    stop_atr_multiple: float = 1.5
    reward_risk: float = 2.0
    window: int = 300


class EmaCrossoverStrategy:
    """BUY on the bar EMA-fast crosses above EMA-slow with RSI confirming."""
    name = "ema9_21_crossover"

    def __init__(self, params: CrossoverParams | None = None):
        self.p = params or CrossoverParams()

    def min_candles(self) -> int:
        p = self.p
        return max(p.ema_slow, p.rsi_period + 1, p.atr_period + 1) + 2

    def evaluate(self, symbol: str, candles: Sequence[Candle]) -> Signal:
        p = self.p
        candles = candles[-p.window:]
        if len(candles) < self.min_candles():
            return _hold(symbol, self.name, candles, "Insufficient data.")
        closes = [c.close for c in candles]
        f, s = ind.ema(closes, p.ema_fast), ind.ema(closes, p.ema_slow)
        r = ind.rsi(closes, p.rsi_period)[-1]
        a = ind.atr(candles, p.atr_period)[-1]
        cur = candles[-1]
        snap = {"ema_fast": round(f[-1], 4), "ema_slow": round(s[-1], 4), "rsi": round(r, 2), "atr": round(a, 4)}
        crossed_up = f[-2] <= s[-2] and f[-1] > s[-1]
        crossed_dn = f[-2] >= s[-2] and f[-1] < s[-1]
        if crossed_up and p.rsi_min <= r <= p.rsi_max and cur.close > s[-1]:
            return _long(symbol, self.name, cur, cur.close, cur.close - p.stop_atr_multiple * a, p.reward_risk,
                         f"BUY: EMA{p.ema_fast} crossed above EMA{p.ema_slow}; RSI {r:.1f} in "
                         f"{p.rsi_min:.0f}-{p.rsi_max:.0f}; close above EMA{p.ema_slow}", snap)
        if crossed_dn:
            return _exit(symbol, self.name, cur, cur.close, a, p.reward_risk,
                         f"SELL (exit longs): EMA{p.ema_fast} crossed below EMA{p.ema_slow}", snap)
        return _hold(symbol, self.name, candles,
                     "HOLD: no EMA crossover on this bar" if not crossed_up else
                     f"HOLD: crossover but RSI {r:.1f} outside {p.rsi_min:.0f}-{p.rsi_max:.0f}", snap)


@dataclass
class VolumeBreakoutParams:
    lookback: int = 20
    volume_period: int = 20
    volume_multiple: float = 2.0
    atr_period: int = 14
    stop_atr_multiple: float = 1.5
    reward_risk: float = 2.0
    window: int = 300


class VolumeBreakoutStrategy:
    """BUY when the close clears the prior N-bar high on a volume surge."""
    name = "volume_breakout"

    def __init__(self, params: VolumeBreakoutParams | None = None):
        self.p = params or VolumeBreakoutParams()

    def min_candles(self) -> int:
        p = self.p
        return max(p.lookback + 1, p.volume_period + 1, p.atr_period + 1) + 1

    def evaluate(self, symbol: str, candles: Sequence[Candle]) -> Signal:
        p = self.p
        candles = candles[-p.window:]
        if len(candles) < self.min_candles():
            return _hold(symbol, self.name, candles, "Insufficient data.")
        cur = candles[-1]
        support, resistance = ind.support_resistance(candles, p.lookback)
        vol_avg = ind.sma([c.volume for c in candles[:-1]], p.volume_period)[-1]
        vr = cur.volume / vol_avg if vol_avg else 0.0
        a = ind.atr(candles, p.atr_period)[-1]
        snap = {"support": support, "resistance": resistance, "volume_ratio": round(vr, 2), "atr": round(a, 4)}
        if cur.close > resistance and vr >= p.volume_multiple and cur.close > cur.open:
            # Invalidation just under the broken level, no wider than the ATR
            # multiple and never tighter than half an ATR.
            stop = max(resistance - 0.5 * a, cur.close - p.stop_atr_multiple * a)
            stop = min(stop, cur.close - 0.5 * a)
            return _long(symbol, self.name, cur, cur.close, stop, p.reward_risk,
                         f"BUY: close {cur.close:.2f} above {p.lookback}-bar high {resistance:.2f} on "
                         f"{vr:.2f}x volume", snap)
        if cur.close < support and vr >= p.volume_multiple:
            return _exit(symbol, self.name, cur, cur.close, a, p.reward_risk,
                         f"SELL (exit longs): close below {p.lookback}-bar low {support:.2f} on {vr:.2f}x volume",
                         snap)
        return _hold(symbol, self.name, candles,
                     f"HOLD: close {cur.close:.2f} vs range {support:.2f}-{resistance:.2f}, volume {vr:.2f}x", snap)


@dataclass
class PullbackParams:
    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    rsi_trigger: float = 40.0
    atr_period: int = 14
    stop_atr_multiple: float = 1.5
    reward_risk: float = 2.0
    window: int = 300


class RsiPullbackStrategy:
    """In an uptrend, BUY when RSI recovers back above the trigger level."""
    name = "rsi_pullback"

    def __init__(self, params: PullbackParams | None = None):
        self.p = params or PullbackParams()

    def min_candles(self) -> int:
        p = self.p
        return max(p.ema_slow, p.rsi_period + 2, p.atr_period + 1) + 2

    def evaluate(self, symbol: str, candles: Sequence[Candle]) -> Signal:
        p = self.p
        candles = candles[-p.window:]
        if len(candles) < self.min_candles():
            return _hold(symbol, self.name, candles, "Insufficient data.")
        closes = [c.close for c in candles]
        f, s = ind.ema(closes, p.ema_fast), ind.ema(closes, p.ema_slow)
        r = ind.rsi(closes, p.rsi_period)
        a = ind.atr(candles, p.atr_period)[-1]
        cur = candles[-1]
        snap = {"ema_fast": round(f[-1], 4), "ema_slow": round(s[-1], 4), "rsi": round(r[-1], 2),
                "atr": round(a, 4)}
        uptrend = f[-1] > s[-1] and cur.close > s[-1]
        if uptrend and r[-2] < p.rsi_trigger <= r[-1]:
            swing_low = min(c.low for c in candles[-4:])
            stop = min(swing_low - 0.2 * a, cur.close - p.stop_atr_multiple * a)
            return _long(symbol, self.name, cur, cur.close, stop, p.reward_risk,
                         f"BUY: uptrend (EMA{p.ema_fast} > EMA{p.ema_slow}); RSI recovered "
                         f"{r[-2]:.1f} -> {r[-1]:.1f} through {p.rsi_trigger:.0f}", snap)
        if f[-1] < s[-1] and cur.close < s[-1] and r[-1] < 50:
            return _exit(symbol, self.name, cur, cur.close, a, p.reward_risk,
                         f"SELL (exit longs): trend down, RSI {r[-1]:.1f}", snap)
        return _hold(symbol, self.name, candles,
                     "HOLD: " + ("no uptrend" if not uptrend else f"RSI {r[-1]:.1f} not crossing {p.rsi_trigger:.0f}"),
                     snap)


STRATEGIES = {
    EmaRsiBreakoutStrategy.name: (EmaRsiBreakoutStrategy, StrategyParams),
    EmaCrossoverStrategy.name: (EmaCrossoverStrategy, CrossoverParams),
    VolumeBreakoutStrategy.name: (VolumeBreakoutStrategy, VolumeBreakoutParams),
    RsiPullbackStrategy.name: (RsiPullbackStrategy, PullbackParams),
}


def make_strategy(name: str, params: dict | None = None):
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}; choose from {', '.join(STRATEGIES)}")
    cls, pcls = STRATEGIES[name]
    allowed = {f.name for f in fields(pcls)}
    bad = set(params or {}) - allowed
    if bad:
        raise ValueError(f"unknown parameter(s) for {name}: {', '.join(sorted(bad))}")
    return cls(pcls(**(params or {})))


def strategy_params(strategy) -> dict:
    p = getattr(strategy, "p", None)
    return asdict(p) if is_dataclass(p) and not isinstance(p, type) else {}
