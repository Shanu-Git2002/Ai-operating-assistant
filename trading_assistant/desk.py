"""
The trading desk as the assistant sees it: a small, voice-friendly facade over
the trading module, used by actions/stock_trading.py.

It reads and analyses. It never places an order of any kind.

  can:     status · analyse a symbol · scan the watchlist · read the paper
           portfolio and P&L · switch ANALYSIS <-> PAPER · engage the kill switch
  refuses: LIVE mode (disabled in this build) · resetting the kill switch
           (screen or CLI only, never by voice) · buy/sell requests (real
           orders are disabled; paper orders by voice are not connected yet)

Every reply says where its prices came from and that it is not advice.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from .ai_explainer import SignalExplainer
from .analysis import MarketAnalyzer
from .config import ConfigError, LiveTradingDisabled, TradingConfig
from .kill_switch import KillSwitch
from .market_data import MarketDataError, YahooCandles
from .session import now_ist
from .status import collect_status
from .storage import Storage

DEFAULT_WATCHLIST = ["AXISBANK", "HDFCBANK", "ICICIBANK", "INFY", "IRFC", "ITC", "LT", "RELIANCE", "SBIN", "TCS"]
ALIASES = {"INFOSYS": "INFY", "RELIANCE INDUSTRIES": "RELIANCE", "SBI": "SBIN", "STATE BANK": "SBIN",
           "STATE BANK OF INDIA": "SBIN", "HDFC BANK": "HDFCBANK", "ICICI": "ICICIBANK", "ICICI BANK": "ICICIBANK",
           "AXIS": "AXISBANK", "AXIS BANK": "AXISBANK", "L&T": "LT", "LARSEN": "LT", "LARSEN AND TOUBRO": "LT",
           "TATA CONSULTANCY": "TCS", "TATA CONSULTANCY SERVICES": "TCS"}
TIMEFRAMES = {"5m": "FIVE_MINUTE", "5min": "FIVE_MINUTE", "15m": "FIFTEEN_MINUTE", "15min": "FIFTEEN_MINUTE",
              "1d": "ONE_DAY", "daily": "ONE_DAY", "day": "ONE_DAY"}
TF_LABEL = {"FIVE_MINUTE": "5-minute", "FIFTEEN_MINUTE": "15-minute", "ONE_DAY": "daily"}
STRATEGY_LABEL = {"ema9_21_rsi_breakout": "EMA9/21 + RSI breakout", "ema9_21_crossover": "EMA9/21 crossover",
                  "volume_breakout": "Volume breakout", "rsi_pullback": "RSI pullback"}
NOT_ADVICE = "Analysis only, not investment advice."
NO_ORDERS = ("I can't place orders. Real (LIVE) trading is disabled in this build, and paper orders "
             "by voice aren't connected yet. I can analyse the stock or show the paper portfolio instead.")


@dataclass
class Reply:
    text: str                       # short: what the assistant says
    detail: str = ""                # longer: what the screen shows
    data: dict = field(default_factory=dict)


def normalise_symbol(raw: str) -> str:
    s = " ".join((raw or "").upper().replace(".NS", "").split())
    return ALIASES.get(s, s.replace(" ", ""))


def verdict_text(sigs: list[dict]) -> str:
    """One sentence summarising every strategy's action. SELL means 'exit an
    existing holding'; the module never sells short."""
    n = len(sigs)
    by = {a: [s for s in sigs if s["action"] == a] for a in ("BUY", "SELL", "HOLD")}
    parts = [f"{len(v)} {a}" for a, v in by.items() if v]
    out = f"Of {n} strategies: {', '.join(parts)}."
    if by["BUY"]:
        b = by["BUY"][0]
        out += (f" {STRATEGY_LABEL.get(b['strategy'], b['strategy'])}: entry near {_inr(b['entry'])}, "
                f"stop-loss {_inr(b['stop_loss'])}, target {_inr(b['target'])}.")
    else:
        out += " No entry signal right now."
    if by["SELL"]:
        out += " SELL here means an exit signal for anyone already holding; it is not a short sale."
    if by["BUY"] and by["SELL"]:
        out += " The strategies disagree, which is itself a reason for caution."
    return out


def _inr(x) -> str:
    return "—" if x is None else f"₹{x:,.2f}"


class TradingDesk:
    def __init__(self, storage: Optional[Storage] = None, data=None,
                 clock: Callable[[], datetime] = now_ist):
        self.storage = storage or Storage()
        self.data = data or YahooCandles()
        self.clock = clock
        self.kill = KillSwitch(self.storage)

    # ── configuration ────────────────────────────────────────────────────
    def _config(self) -> TradingConfig:
        raw = self.storage.get_config("trading_config")
        try:
            return TradingConfig.from_json(raw) if raw else TradingConfig()
        except ConfigError:
            return TradingConfig()          # unreadable or LIVE-tampered -> safe default (ANALYSIS)

    def watchlist(self) -> list[str]:
        return self._config().watchlist or self.storage.get_watchlist() or list(DEFAULT_WATCHLIST)

    # ── read-only ────────────────────────────────────────────────────────
    def status(self) -> Reply:
        s = collect_status(self.storage, check_keyring=False)
        k = s["kill_switch"]
        pnl = self.storage.pnl_summary(self.clock().date())
        n = s["activity"]["open_positions"]
        text = (f"Trading mode is {s['mode']['mode']}. Kill switch is "
                f"{'ENGAGED' if k.get('engaged') else 'released'}. Real orders are disabled; LIVE trading is "
                f"locked in this build. {n} open paper position{'s' if n != 1 else ''}; today's realised paper "
                f"P&L is {_inr(pnl['net_pnl'])} net of {_inr(pnl['charges'])} charges. "
                f"Market data comes from {self.data.source}; Angel One is not connected.")
        detail = "\n".join([
            f"Mode: {s['mode']['mode']} ({s['mode']['source']})",
            f"Kill switch: {'ENGAGED — ' + str(k.get('reason')) if k.get('engaged') else 'released'}",
            "Real broker orders: DISABLED", f"Paper orders: {s['order_placement']['simulated_paper_orders']}",
            f"Watchlist: {', '.join(self.watchlist())}", f"Market data: {self.data.source}",
            "Angel One: not connected", f"Open paper positions: {n}",
            f"Today (paper): gross {_inr(pnl['gross_pnl'])} · charges {_inr(pnl['charges'])} · net {_inr(pnl['net_pnl'])}"])
        return Reply(text, detail, {"status": s, "pnl_today": pnl})

    def analyze(self, symbol: str, timeframe: str = "15m") -> Reply:
        sym, interval = normalise_symbol(symbol), TIMEFRAMES.get((timeframe or "15m").lower(), "FIFTEEN_MINUTE")
        if not sym:
            return Reply("Which stock should I analyse? Tell me its NSE symbol, like INFY or TCS.")
        try:
            candles = self.data.candles(sym, interval)
        except MarketDataError as e:
            return Reply(f"I couldn't get prices for {sym}: {e}.")
        out = MarketAnalyzer(self.storage, SignalExplainer(), interval=interval,
                             clock=self.clock).analyze(sym, candles)
        ctx, sigs = out["context"], out["signals"]
        if "last_close" not in ctx:
            return Reply(f"There isn't enough {TF_LABEL[interval]} history for {sym} yet.")
        as_of = datetime.fromisoformat(ctx["as_of"]).strftime("%d %b %H:%M" if interval != "ONE_DAY" else "%d %b %Y")
        head = (f"{sym}, {TF_LABEL[interval]} chart, last closed bar {as_of}: close {_inr(ctx['last_close'])}, "
                f"trend {ctx['trend']}, RSI {ctx['rsi14']}.")
        verdict = " " + verdict_text(sigs)
        conf = " Confidence isn't shown: the strategies don't have enough out-of-sample trades yet."
        text = head + verdict + conf + f" Prices from {self.data.source}. {NOT_ADVICE}"
        lines = [head, ""]
        for s in sigs:
            lines.append(f"{STRATEGY_LABEL.get(s['strategy'], s['strategy'])}: {s['action']}")
            lines.append(f"  {s['reason']}")
            if s["action"] == "BUY":
                lines.append(f"  entry {_inr(s['entry'])} · stop {_inr(s['stop_loss'])} · target {_inr(s['target'])}"
                             f" · R:R {s['risk_reward']}")
        lines += ["", f"Support {_inr(ctx['support_20'])} · resistance {_inr(ctx['resistance_20'])} · "
                      f"EMA9 {ctx['ema9']} · EMA21 {ctx['ema21']}", f"Data: {self.data.source}", NOT_ADVICE]
        return Reply(text, "\n".join(lines), out)

    def top_picks(self, timeframe: str = "15m", limit: int = 5) -> Reply:
        interval = TIMEFRAMES.get((timeframe or "15m").lower(), "FIFTEEN_MINUTE")
        data, failed = {}, []
        for sym in self.watchlist():
            try:
                data[sym] = self.data.candles(sym, interval)
            except MarketDataError:
                failed.append(sym)
        if not data:
            return Reply("I couldn't get market data for the watchlist right now.")
        picks = MarketAnalyzer(self.storage, interval=interval, clock=self.clock).top_opportunities(data, limit)
        miss = f" No data for {', '.join(failed)}." if failed else ""
        if not picks:
            return Reply(f"No BUY signals on the {TF_LABEL[interval]} chart across {len(data)} watchlist stocks "
                         f"right now.{miss} Prices from {self.data.source}. {NOT_ADVICE}", data={"picks": []})
        names = ", ".join(f"{p['symbol']} ({STRATEGY_LABEL.get(p['strategy'], p['strategy'])})" for p in picks)
        text = (f"{len(picks)} BUY signal{'s' if len(picks) != 1 else ''} on the {TF_LABEL[interval]} chart: {names}. "
                f"These are rule-based signals, not ranked by any proven edge.{miss} Prices from {self.data.source}. {NOT_ADVICE}")
        detail = "\n".join(f"{p['symbol']} · {STRATEGY_LABEL.get(p['strategy'], p['strategy'])}\n  entry {_inr(p['entry'])} · "
                           f"stop {_inr(p['stop_loss'])} · target {_inr(p['target'])} · R:R {p['risk_reward']}"
                           for p in picks) + f"\n\nData: {self.data.source}\n{NOT_ADVICE}"
        return Reply(text, detail, {"picks": picks})

    def portfolio(self) -> Reply:
        pos = self.storage.positions()
        pnl = self.storage.pnl_summary(self.clock().date())
        if not pos:
            return Reply(f"There are no open paper positions. Today's realised paper P&L is {_inr(pnl['net_pnl'])} "
                         f"net of charges. This is a paper account; no real money is involved.", data={"pnl_today": pnl})
        lines = [f"{p.symbol}: {p.qty} @ {_inr(p.avg_price)} · stop {_inr(p.stop_loss)} · target {_inr(p.target)}"
                 for p in pos.values()]
        text = (f"{len(pos)} open paper position{'s' if len(pos) != 1 else ''}: "
                + "; ".join(f"{p.symbol} {p.qty} shares at {_inr(p.avg_price)}" for p in pos.values())
                + f". Today's realised paper P&L is {_inr(pnl['net_pnl'])} net of {_inr(pnl['charges'])} charges.")
        return Reply(text, "\n".join(lines + ["", f"Today: gross {_inr(pnl['gross_pnl'])} · charges "
                                                  f"{_inr(pnl['charges'])} · net {_inr(pnl['net_pnl'])}", "Paper account (simulated)."]),
                     {"positions": [p.symbol for p in pos.values()], "pnl_today": pnl})

    # ── state changes (safe direction only) ───────────────────────────────
    def set_mode(self, mode: str) -> Reply:
        want = (mode or "").strip().upper()
        if want == "LIVE":
            self.storage.audit(self.clock(), "voice", "config.set_mode_denied", {"mode": "LIVE"})
            return Reply("I can't switch to LIVE. Real-money trading is disabled in this build. "
                         "ANALYSIS and PAPER are available.")
        if want not in ("ANALYSIS", "PAPER"):
            return Reply("The modes are ANALYSIS (signals only) and PAPER (simulated orders).")
        cfg = self._config()
        try:
            cfg.mode = want
            cfg.validate()
        except (LiveTradingDisabled, ConfigError) as e:
            return Reply(f"Mode not changed: {e}")
        self.storage.set_config("trading_config", cfg.to_json(), self.clock())
        self.storage.audit(self.clock(), "voice", "config.set_mode", {"mode": want})
        extra = (" Paper orders by voice aren't connected yet, so nothing will be traded automatically."
                 if want == "PAPER" else " No orders of any kind are placed in this mode.")
        return Reply(f"Trading mode set to {want}.{extra}")

    def engage_kill_switch(self, reason: str = "") -> Reply:
        self.kill.engage(reason or "engaged by voice", "voice", self.clock())
        return Reply("Kill switch engaged. All new trading is blocked. It can only be released from the "
                     "screen or the command line, not by voice.")

    def reset_kill_switch(self) -> Reply:
        try:
            self.kill.reset("requested by voice", "voice", self.clock())
        except PermissionError:
            pass
        return Reply("For safety, the kill switch can't be released by voice. Please release it from the "
                     "trading screen or the command line.")

    def refuse_order(self) -> Reply:
        self.storage.audit(self.clock(), "voice", "order.denied", {"why": "orders are not available by voice"})
        return Reply(NO_ORDERS)
