"""
Market analysis service: runs every registered strategy on a symbol's closed
candles, records each signal, attaches calibrated confidence where (and only
where) out-of-sample history supports it, and asks the explainer to describe
the result. Read-only: it never places, sizes or approves anything.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional, Sequence

from . import indicators as ind
from .ai_explainer import SignalExplainer, facts_for
from .calibration import attach_calibration
from .models import Action, Candle, Signal
from .session import now_ist
from .storage import Storage
from .strategies import STRATEGIES, make_strategy


def market_context(candles: Sequence[Candle]) -> dict:
    """Plain descriptive statistics of the last closed bars — no forecasting."""
    if len(candles) < 22:
        return {"note": "insufficient data"}
    closes = [c.close for c in candles[-300:]]
    e9, e21 = ind.ema(closes, 9)[-1], ind.ema(closes, 21)[-1]
    r = ind.rsi(closes, 14)[-1]
    sup, res = ind.support_resistance(list(candles[-300:]), 20)
    first, last = candles[-min(len(candles), 26)], candles[-1]
    return {"last_close": last.close, "as_of": last.ts.isoformat(),
            "trend": "UP" if e9 > e21 else "DOWN" if e9 < e21 else "FLAT",
            "ema9": round(e9, 2), "ema21": round(e21, 2), "rsi14": round(r, 1),
            "support_20": sup, "resistance_20": res,
            "change_pct_recent": round((last.close - first.close) / first.close * 100, 2)}


class MarketAnalyzer:
    def __init__(self, storage: Storage, explainer: Optional[SignalExplainer] = None,
                 strategies: Optional[Sequence[str]] = None, interval: str = "FIFTEEN_MINUTE",
                 clock: Callable[[], datetime] = now_ist, mode: str = "ANALYSIS"):
        self.storage = storage
        self.explainer = explainer or SignalExplainer()
        self.names = list(strategies or STRATEGIES)
        self.strats = [make_strategy(n) for n in self.names]
        self.interval = interval
        self.clock = clock
        self.mode = mode

    def analyze(self, symbol: str, candles: Sequence[Candle], explain: bool = True,
                language: Optional[str] = None) -> dict:
        now = self.clock()
        out = {"symbol": symbol, "interval": self.interval, "context": market_context(candles),
               "signals": [], "is_live_performance": False}
        for st in self.strats:
            sig = attach_calibration(st.evaluate(symbol, candles), self.storage, self.interval)
            sid = self.storage.record_signal(sig, self.mode, now)
            entry = {"signal_id": sid, "strategy": sig.strategy, "action": sig.action.value,
                     "entry": sig.entry, "stop_loss": sig.stop_loss, "target": sig.target,
                     "risk_reward": sig.risk_reward, "reason": sig.reason, "confidence": sig.confidence,
                     "confidence_basis": sig.indicators.get("confidence_basis")}
            if explain:
                bt = self.storage.latest_backtest("walk_forward", sig.strategy, self.interval)
                exp = self.explainer.explain(sig, bt["metrics"] if bt else None, language)
                self.storage.save_explanation(now, sid, exp, facts_for(sig, bt["metrics"] if bt else None))
                entry["explanation"] = exp.text
                entry["explanation_source"] = exp.source
            out["signals"].append(entry)
        return out

    def top_opportunities(self, data: dict[str, Sequence[Candle]], limit: int = 5) -> list[dict]:
        """BUY signals across the watchlist, ranked deterministically:
        calibrated OOS expectancy first (when it exists), then reward/risk,
        then symbol. The ranking criteria travel with the result."""
        found = []
        for sym, cs in data.items():
            for st in self.strats:
                sig = attach_calibration(st.evaluate(sym, cs), self.storage, self.interval)
                if sig.action is not Action.BUY:
                    continue
                bt = self.storage.latest_backtest("walk_forward", sig.strategy, self.interval)
                exp_oos = bt["metrics"].get("expectancy_per_trade") if bt and (bt["metrics"].get("trades") or 0) >= 30 else None
                found.append({"symbol": sym, "strategy": sig.strategy, "entry": sig.entry,
                              "stop_loss": sig.stop_loss, "target": sig.target,
                              "risk_reward": sig.risk_reward, "reason": sig.reason,
                              "confidence": sig.confidence, "oos_expectancy": exp_oos})
        found.sort(key=lambda f: (-(f["oos_expectancy"] if f["oos_expectancy"] is not None else -1e18),
                                  -(f["risk_reward"] or 0), f["symbol"]))
        for f in found:
            f["ranking"] = "OOS expectancy (if ≥30 OOS trades), then reward/risk, then symbol"
        return found[:limit]
