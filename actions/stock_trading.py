"""
Stock market analysis and the paper-trading desk (trading_assistant/).

Read-and-analyse only. This tool cannot place, modify or cancel any order:
real (LIVE) trading is disabled in the trading module itself, and buy/sell
requests get a fixed refusal from TradingDesk.refuse_order().
"""
from __future__ import annotations

import threading

_desk = None
_desk_lock = threading.Lock()


def _get_desk():
    global _desk
    with _desk_lock:
        if _desk is None:
            from trading_assistant.desk import TradingDesk
            _desk = TradingDesk()
        return _desk


def _log(msg: str, player) -> None:
    if player:
        try:
            player.write_log(f"Trading: {msg}")
        except Exception:
            pass


def stock_trading(parameters: dict, player=None) -> str:
    p = parameters or {}
    action = str(p.get("action") or "status").strip().lower()
    symbol = str(p.get("symbol") or "").strip()
    timeframe = str(p.get("timeframe") or "15m").strip()
    try:
        desk = _get_desk()
        if action == "analyze":
            r = desk.analyze(symbol, timeframe)
        elif action == "top_picks":
            r = desk.top_picks(timeframe)
        elif action == "portfolio":
            r = desk.portfolio()
        elif action == "set_mode":
            r = desk.set_mode(str(p.get("mode") or ""))
        elif action == "kill_switch_on":
            r = desk.engage_kill_switch(str(p.get("reason") or ""))
        elif action == "kill_switch_off":
            r = desk.reset_kill_switch()
        elif action in ("buy", "sell"):
            r = desk.refuse_order()
        else:
            r = desk.status()
    except Exception as e:
        msg = f"The trading module hit an error ({type(e).__name__}). Nothing was traded."
        _log(msg, player)
        return msg
    _log(f"{action} {symbol}".strip(), player)
    if player and r.detail:
        try:
            title = {"analyze": f"TRADING · {str(r.data.get('symbol') or symbol).upper()[:30]}", "top_picks": "TRADING · TOP SIGNALS",
                     "portfolio": "TRADING · PAPER PORTFOLIO"}.get(action, "TRADING DESK")
            player.show_content(title, r.detail)
        except Exception:
            pass
    return r.text


TOOL = {
    "name": "stock_trading",
    "description": (
        "Indian stock market (NSE) analysis and the user's PAPER trading desk. Use for: analysing a stock "
        "(technical signals: trend, RSI, EMA, breakout, entry/stop-loss/target), scanning the watchlist for "
        "BUY signals, the paper portfolio and today's P&L, trading status, switching between ANALYSIS and "
        "PAPER mode, and the trading kill switch. It CANNOT place real orders; if the user asks to buy or sell "
        "shares, call this with action buy/sell and relay the answer. NEVER use browser_control, "
        "computer_control or any website to trade on a broker such as Angel One. Results are analysis, not advice."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": (
                "status | analyze | top_picks | portfolio | set_mode | kill_switch_on | kill_switch_off | buy | sell")},
            "symbol": {"type": "STRING", "description": "NSE symbol for analyze/buy/sell, e.g. INFY, TCS, RELIANCE, SBIN"},
            "timeframe": {"type": "STRING", "description": "5m | 15m (default) | 1d"},
            "mode": {"type": "STRING", "description": "For set_mode: ANALYSIS or PAPER"},
            "reason": {"type": "STRING", "description": "Optional reason when turning the kill switch on"},
        },
        "required": ["action"],
    },
    "handler": stock_trading,
}
