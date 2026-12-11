"""Read-only portfolio / bot status snapshot — what voice and the dashboard show."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .broker.base import BrokerError

if TYPE_CHECKING:
    from .execution import ExecutionEngine


def snapshot(engine: "ExecutionEngine") -> dict:
    now = engine.clock()
    st = engine.storage
    positions, unrealized, value = [], 0.0, 0.0
    for p in st.positions().values():
        ltp = None
        if engine.broker is not None:
            try:
                ltp = engine.broker.quote(p.symbol).ltp
            except BrokerError:
                pass
        u = (ltp - p.avg_price) * p.qty if ltp is not None else None
        if u is not None:
            unrealized += u
            value += ltp * p.qty
        positions.append({"symbol": p.symbol, "qty": p.qty, "avg_price": round(p.avg_price, 2),
                          "ltp": ltp, "stop_loss": p.stop_loss, "target": p.target,
                          "unrealized_pnl": round(u, 2) if u is not None else None})
    cash = None
    if engine.broker is not None:
        try:
            cash = engine.broker.funds().available_cash
        except BrokerError:
            pass
    realized = st.realized_pnl_on(now.date())
    today = st.pnl_summary(now.date())
    lim = engine.cfg.limits
    day = realized + unrealized
    return {
        "at": now.isoformat(),
        "mode": engine.mode.value,
        "kill_switch": engine.kill.status(),
        "halts": engine.halts,
        "cash": cash,
        "positions_value": round(value, 2),
        "positions": positions,
        "open_orders": len(st.active_orders()),
        "realized_pnl_today": round(realized, 2),          # NET of all charges
        "realized_today": {"gross": today["gross_pnl"], "charges": today["charges"],
                           "net": today["net_pnl"], "closed_trades": today["closed_trades"]},
        "unrealized_pnl": round(unrealized, 2),
        "risk_utilization": {
            "daily_loss_used_pct": round(max(0.0, -day) / lim.max_daily_loss * 100, 1),
            "positions_used": f"{len(positions)}/{lim.max_positions}",
        },
    }
