"""
EMA 9/21 + RSI + volume breakout — the deterministic signal source.

Long-only. A SELL signal means "the long setup is broken": the execution engine
uses it to close an open long, never to open a short.

Nothing here is a prediction of profit. A signal is a set of rule matches, and
`reason` lists exactly which rules matched or failed so it can be audited.
"""
from __future__ import annotations

from typing import Sequence

from . import indicators as ind
from .config import StrategyParams
from .models import Action, Candle, Signal

NAME = "ema9_21_rsi_breakout"


class EmaRsiBreakoutStrategy:
    name = NAME

    def __init__(self, params: StrategyParams | None = None):
        self.p = params or StrategyParams()

    def min_candles(self) -> int:
        p = self.p
        return max(p.ema_slow, p.rsi_period + 1, p.volume_period, p.sr_lookback, p.atr_period + 1) + 2

    def evaluate(self, symbol: str, candles: Sequence[Candle]) -> Signal:
        p = self.p
        candles = candles[-p.window:]
        if len(candles) < self.min_candles():
            last = candles[-1] if candles else None
            return Signal(symbol, Action.HOLD, last.close if last else 0.0, None, None, None,
                          self.name, last.ts if last else None,
                          f"Insufficient data: {len(candles)} candles, need {self.min_candles()}.")

        closes = [c.close for c in candles]
        vols = [c.volume for c in candles]
        cur, prev = candles[-1], candles[-2]
        e_fast = ind.ema(closes, p.ema_fast)
        e_slow = ind.ema(closes, p.ema_slow)
        r = ind.rsi(closes, p.rsi_period)[-1]
        vol_avg = ind.sma(vols[:-1], p.volume_period)[-1]
        vol_ratio = cur.volume / vol_avg if vol_avg else 0.0
        a = ind.atr(candles, p.atr_period)[-1]
        support, resistance = ind.support_resistance(candles, p.sr_lookback)
        pattern = ind.candle_pattern(prev, cur)
        tr = ind.trend(cur.close, e_fast[-1], e_slow[-1], e_fast[-2])

        snapshot = {
            "ema_fast": round(e_fast[-1], 4), "ema_slow": round(e_slow[-1], 4),
            "rsi": round(r, 2), "volume_ratio": round(vol_ratio, 2), "atr": round(a, 4),
            "support": support, "resistance": resistance, "pattern": pattern, "trend": tr,
        }
        entry = cur.close

        # ── long setup ──────────────────────────────────────────────────
        # (passed?, wording if passed, wording if failed). A failed rule is
        # always worded as NOT happening, so neither a reader nor an LLM can
        # mistake it for a fact.
        rules = [
            (tr == "UP", f"trend up (EMA{p.ema_fast} > EMA{p.ema_slow}, rising)",
             f"trend is {tr}, not up"),
            (p.rsi_buy_min <= r <= p.rsi_buy_max, f"RSI {r:.1f} within {p.rsi_buy_min:.0f}-{p.rsi_buy_max:.0f}",
             f"RSI {r:.1f} outside {p.rsi_buy_min:.0f}-{p.rsi_buy_max:.0f}"),
            (entry > resistance, f"close {entry:.2f} broke resistance {resistance:.2f}",
             f"close {entry:.2f} is NOT above resistance {resistance:.2f} (no breakout)"),
            (cur.close > cur.open, "bullish candle", "candle is not bullish"),
            (vol_ratio >= p.volume_multiple, f"volume {vol_ratio:.2f}x avg (need {p.volume_multiple}x)",
             f"volume only {vol_ratio:.2f}x avg, below the required {p.volume_multiple}x"),
            (pattern not in ind.BEARISH_PATTERNS, "no bearish reversal pattern",
             f"bearish pattern {pattern}"),
        ]
        checks = {ok_text: ok for ok, ok_text, _ in rules}
        if all(checks.values()):
            # The broken resistance is the natural invalidation level; the ATR
            # floor stops a tiny range from producing an absurdly tight stop.
            stop = min(resistance - 0.25 * a, entry - p.stop_atr_multiple * a)
            stop = max(stop, entry - 3 * a)
            risk = entry - stop
            if risk > 0:
                target = entry + p.reward_risk * risk
                return Signal(symbol, Action.BUY, round(entry, 2), round(stop, 2), round(target, 2),
                              round(p.reward_risk, 2), self.name, cur.ts,
                              "BUY: " + "; ".join(checks) + (f"; pattern {pattern}" if pattern else ""),
                              None, snapshot)

        # ── long setup broken ───────────────────────────────────────────
        breakdown = support is not None and entry < support and vol_ratio >= p.volume_multiple
        bearish = tr == "DOWN" and r < 50
        if breakdown or bearish:
            why = []
            if bearish:
                why.append(f"trend down (EMA{p.ema_fast} < EMA{p.ema_slow}), RSI {r:.1f} < 50")
            if breakdown:
                why.append(f"close {entry:.2f} broke support {support:.2f} on {vol_ratio:.2f}x volume")
            if pattern in ind.BEARISH_PATTERNS:
                why.append(f"pattern {pattern}")
            stop = entry + p.stop_atr_multiple * a
            target = entry - p.reward_risk * (stop - entry)
            return Signal(symbol, Action.SELL, round(entry, 2), round(stop, 2), round(target, 2),
                          round(p.reward_risk, 2), self.name, cur.ts,
                          "SELL (exit longs): " + "; ".join(why), None, snapshot)

        failed = [bad for ok, _, bad in rules if not ok]
        return Signal(symbol, Action.HOLD, round(entry, 2), None, None, None, self.name, cur.ts,
                      "HOLD. Rules not met: " + "; ".join(failed), None, snapshot)
