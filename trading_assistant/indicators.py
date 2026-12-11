"""
Technical indicators, pure Python, no pandas.

Every function returns a list aligned with its input; positions without enough
history hold None, so callers never mistake a warm-up value for a real one.
"""
from __future__ import annotations

from typing import Optional, Sequence

from .models import Candle


def sma(values: Sequence[float], period: int) -> list[Optional[float]]:
    out: list[Optional[float]] = [None] * len(values)
    if period < 1 or len(values) < period:
        return out
    window = sum(values[:period])
    out[period - 1] = window / period
    for i in range(period, len(values)):
        window += values[i] - values[i - period]
        out[i] = window / period
    return out


def ema(values: Sequence[float], period: int) -> list[Optional[float]]:
    """Seeded with the SMA of the first `period` values, then k = 2/(period+1)."""
    out: list[Optional[float]] = [None] * len(values)
    if period < 1 or len(values) < period:
        return out
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def rsi(closes: Sequence[float], period: int = 14) -> list[Optional[float]]:
    """Wilder's RSI."""
    out: list[Optional[float]] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_g, avg_l = gains / period, losses / period

    def _val(g: float, l: float) -> float:
        if l == 0:
            return 100.0 if g > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + g / l)

    out[period] = _val(avg_g, avg_l)
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
        out[i] = _val(avg_g, avg_l)
    return out


def atr(candles: Sequence[Candle], period: int = 14) -> list[Optional[float]]:
    """Wilder's Average True Range."""
    n = len(candles)
    out: list[Optional[float]] = [None] * n
    if n <= period:
        return out
    trs = [candles[0].high - candles[0].low]
    for i in range(1, n):
        c, p = candles[i], candles[i - 1]
        trs.append(max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)))
    prev = sum(trs[1:period + 1]) / period
    out[period] = prev
    for i in range(period + 1, n):
        prev = (prev * (period - 1) + trs[i]) / period
        out[i] = prev
    return out


def support_resistance(candles: Sequence[Candle], lookback: int = 20) -> tuple[Optional[float], Optional[float]]:
    """Lowest low / highest high of the `lookback` candles BEFORE the last one.

    The last candle is excluded on purpose: a breakout is the current close
    clearing the range that existed before it.
    """
    if len(candles) < lookback + 1:
        return None, None
    window = candles[-lookback - 1:-1]
    return min(c.low for c in window), max(c.high for c in window)


def candle_pattern(prev: Candle, cur: Candle) -> Optional[str]:
    body = abs(cur.close - cur.open)
    rng = cur.high - cur.low
    if rng <= 0:
        return None
    upper = cur.high - max(cur.open, cur.close)
    lower = min(cur.open, cur.close) - cur.low
    prev_bear = prev.close < prev.open
    prev_bull = prev.close > prev.open
    if (prev_bear and cur.close > cur.open and cur.open <= prev.close
            and cur.close >= prev.open):
        return "bullish_engulfing"
    if (prev_bull and cur.close < cur.open and cur.open >= prev.close
            and cur.close <= prev.open):
        return "bearish_engulfing"
    if body <= 0.1 * rng:
        return "doji"
    if lower >= 2 * body and upper <= body:
        return "hammer"
    if upper >= 2 * body and lower <= body:
        return "shooting_star"
    return None


BEARISH_PATTERNS = {"bearish_engulfing", "shooting_star"}
BULLISH_PATTERNS = {"bullish_engulfing", "hammer"}


def trend(close: float, fast: Optional[float], slow: Optional[float],
          fast_prev: Optional[float]) -> str:
    if None in (fast, slow, fast_prev):
        return "UNKNOWN"
    if fast > slow and close > slow and fast >= fast_prev:
        return "UP"
    if fast < slow and close < slow and fast <= fast_prev:
        return "DOWN"
    return "SIDEWAYS"
