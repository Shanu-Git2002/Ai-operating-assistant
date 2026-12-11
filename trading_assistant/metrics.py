"""Performance statistics for backtests. Every figure is net of charges unless
its name says gross. Small samples are flagged, not hidden."""
from __future__ import annotations

import math
from statistics import mean, pstdev
from typing import Sequence

MIN_MEANINGFUL_TRADES = 30


def wilson_interval(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for a win rate — honest at small n."""
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def max_drawdown(equity: Sequence[tuple]) -> tuple[float, float]:
    peak, dd_abs, dd_pct = -math.inf, 0.0, 0.0
    for _, v in equity:
        peak = max(peak, v)
        if peak > 0:
            dd_abs = max(dd_abs, peak - v)
            dd_pct = max(dd_pct, (peak - v) / peak)
    return round(dd_abs, 2), round(dd_pct * 100, 2)


def _daily_sharpe(equity: Sequence[tuple]) -> float | None:
    by_day: dict = {}
    for ts, v in equity:
        by_day[ts.date()] = v
    vals = [by_day[d] for d in sorted(by_day)]
    if len(vals) < 21:
        return None
    rets = [(b - a) / a for a, b in zip(vals, vals[1:]) if a > 0]
    sd = pstdev(rets) if len(rets) > 1 else 0
    return round(mean(rets) / sd * math.sqrt(252), 2) if sd > 0 else None


def compute_metrics(trades: Sequence, equity: Sequence[tuple], initial_capital: float) -> dict:
    n = len(trades)
    net = [t.net_pnl for t in trades]
    wins = [x for x in net if x > 0]
    losses = [x for x in net if x <= 0]
    gross_win, gross_loss = sum(wins), abs(sum(losses))
    final = equity[-1][1] if equity else initial_capital
    dd_abs, dd_pct = max_drawdown(equity)
    streak = worst = 0
    for x in net:
        streak = streak + 1 if x <= 0 else 0
        worst = max(worst, streak)
    rs = [t.r_multiple for t in trades if t.r_multiple is not None]
    planned = [t.planned_rr for t in trades if t.planned_rr is not None]
    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
    avg_win = round(mean(wins), 2) if wins else None
    avg_loss = round(mean(losses), 2) if losses else None
    total_charges = round(sum(t.charges for t in trades), 2)
    gross_total = round(sum(t.gross_pnl for t in trades), 2)
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / n, 4) if n else None,
        "win_rate_95ci": wilson_interval(len(wins), n),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff_ratio": round(avg_win / abs(avg_loss), 3) if avg_win and avg_loss else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "expectancy_per_trade": round(mean(net), 2) if n else None,
        "avg_r_multiple": round(mean(rs), 3) if rs else None,
        "avg_planned_rr": round(mean(planned), 3) if planned else None,
        "gross_pnl": gross_total,
        "total_charges": total_charges,
        "net_pnl": round(sum(net), 2),
        "charges_share_of_gross_moves": (round(total_charges / sum(abs(t.gross_pnl) for t in trades), 4)
                                         if n and any(t.gross_pnl for t in trades) else None),
        "return_pct": round((final - initial_capital) / initial_capital * 100, 3),
        "final_equity": round(final, 2),
        "max_drawdown": dd_abs,
        "max_drawdown_pct": dd_pct,
        "max_consecutive_losses": worst,
        "avg_bars_held": round(mean(t.bars_held for t in trades), 1) if n else None,
        "sharpe_daily_annualised": _daily_sharpe(equity),
        "exit_reasons": reasons,
        "sample_warning": (None if n >= MIN_MEANINGFUL_TRADES else
                           f"Only {n} trades — too few to draw conclusions (need {MIN_MEANINGFUL_TRADES}+)."),
    }
