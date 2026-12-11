"""Plain-text / Markdown reports for backtests and walk-forward runs.
Every report opens with the hypothetical-results banner."""
from __future__ import annotations

from .backtest import BacktestResult
from .walkforward import WalkForwardResult

BANNER = ("> **HYPOTHETICAL RESULTS.** Simulated on historical data with modelled costs and "
          "slippage. Not live or paper performance. Past results do not predict future results.")


def _pct(x):
    return "—" if x is None else f"{x * 100:.1f}%"


def _num(x, nd=2):
    return "—" if x is None else f"{x:,.{nd}f}"


def metrics_rows(m: dict) -> list[tuple[str, str]]:
    ci = m.get("win_rate_95ci")
    return [
        ("Trades", str(m["trades"])),
        ("Win rate (95% CI)", f"{_pct(m['win_rate'])} ({_pct(ci[0])}–{_pct(ci[1])})" if ci else "—"),
        ("Profit factor", _num(m["profit_factor"], 3)),
        ("Avg win / avg loss (₹)", f"{_num(m['avg_win'])} / {_num(m['avg_loss'])}"),
        ("Payoff ratio (realised R:R)", _num(m["payoff_ratio"], 2)),
        ("Planned R:R (avg)", _num(m["avg_planned_rr"], 2)),
        ("Expectancy / trade (₹, net)", _num(m["expectancy_per_trade"])),
        ("Avg R multiple (net)", _num(m["avg_r_multiple"], 3)),
        ("Gross P&L (₹)", _num(m["gross_pnl"])),
        ("Charges (₹)", _num(m["total_charges"])),
        ("Net P&L (₹)", _num(m["net_pnl"])),
        ("Return on capital", f"{_num(m['return_pct'])}%"),
        ("Max drawdown", f"₹{_num(m['max_drawdown'])} ({_num(m['max_drawdown_pct'])}%)"),
        ("Max consecutive losses", str(m["max_consecutive_losses"])),
        ("Exits", ", ".join(f"{k} {v}" for k, v in sorted(m["exit_reasons"].items())) or "—"),
    ]


def _table(rows) -> str:
    return "| Metric | Value |\n|---|---|\n" + "\n".join(f"| {a} | {b} |" for a, b in rows)


def render_backtest(r: BacktestResult, data_source: str) -> str:
    c = r.config
    lines = [f"## Backtest — {c.strategy} · {c.interval} · {c.product}", "", BANNER, "",
             f"- Data: {data_source}; {', '.join(r.symbols)}; {r.data_start:%Y-%m-%d} → {r.data_end:%Y-%m-%d} "
             f"(fingerprint `{r.data_fingerprint}`)",
             f"- Params: `{r.params}`",
             f"- Capital ₹{c.initial_capital:,.0f}; risk/trade ₹{c.limits.max_risk_per_trade:,.0f}; "
             f"daily loss ₹{c.limits.max_daily_loss:,.0f}; slippage {c.slippage.bps} bps; "
             f"costs: {c.charges.source}",
             f"- Signals: {r.signal_counts}; entries missed (gap past limit): {r.missed_entries}", "",
             _table(metrics_rows(r.metrics))]
    if r.metrics.get("sample_warning"):
        lines += ["", f"⚠ {r.metrics['sample_warning']}"]
    return "\n".join(lines)


def render_walk_forward(w: WalkForwardResult, data_source: str) -> str:
    b = w.base
    lines = [f"## Walk-forward — {b.strategy} · {b.interval} · {b.product}", "", BANNER, "",
             f"- Data: {data_source}; {', '.join(w.symbols)} (fingerprint `{w.data_fingerprint}`)",
             f"- Grid: {len(w.grid)} parameter sets; folds: {len(w.folds)}; "
             f"distinct sets chosen: {w.param_stability['distinct_param_sets_chosen']}; "
             f"defaults kept: {w.param_stability['defaults_kept']}", "",
             "| Fold | Train | Test | Chosen | IS trades / PF | OOS trades / PF / net ₹ |", "|---|---|---|---|---|---|"]
    for f in w.folds:
        lines.append(f"| {f.index} | {f.train_start}→{f.train_end} | {f.test_start}→{f.test_end} | "
                     f"`{f.chosen_params or 'defaults'}` | {f.train_metrics['trades']} / "
                     f"{_num(f.train_metrics['profit_factor'], 2)} | {f.test_metrics['trades']} / "
                     f"{_num(f.test_metrics['profit_factor'], 2)} / {_num(f.test_metrics['net_pnl'])} |")
    lines += ["", "**Out-of-sample (pooled across folds)**", "", _table(metrics_rows(w.oos_metrics)), "",
              "**In-sample mean vs out-of-sample**", "",
              "| Metric | In-sample mean | Out-of-sample |", "|---|---|---|"]
    for k, v in w.degradation.items():
        lines.append(f"| {k} | {_num(v['in_sample_mean'], 3)} | {_num(v['out_of_sample'], 3)} |")
    if w.oos_metrics.get("sample_warning"):
        lines += ["", f"⚠ {w.oos_metrics['sample_warning']}"]
    return "\n".join(lines)
