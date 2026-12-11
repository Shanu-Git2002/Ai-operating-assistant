"""
Read-only command line for the Angel One connection.

    python -m trading_assistant.cli set-credentials   # prompts; stores in the OS keyring
    python -m trading_assistant.cli status [--json] [--probe] [--no-keyring]
                                                      # mode, broker, credentials (set/not set), orders
    python -m trading_assistant.cli set-mode ANALYSIS|PAPER   # LIVE is refused
    python -m trading_assistant.cli replay --file candles.json --mode PAPER   # engine replay, no Angel One
    python -m trading_assistant.cli check [SYMBOL]    # login, account reads, candles, 20 s feed
    python -m trading_assistant.cli clear-credentials
    python -m trading_assistant.cli backtest    --symbols IRFC SBIN --interval FIFTEEN_MINUTE --days 60
    python -m trading_assistant.cli walkforward --symbols IRFC SBIN --train-days 20 --test-days 10
    python -m trading_assistant.cli analyze IRFC [--lang hi] [--llm gemini|local|none]

Backtest data comes from Angel One getCandleData (needs credentials), or from
a JSON file of candles with --file ({"data": {SYMBOL: [[iso, o, h, l, c, v], ...]}}).
Backtests are HYPOTHETICAL and are stored, labelled, in the trading database.

Secrets are only ever read with getpass (never argv, never echoed) and only
ever written to the keyring. Nothing here can place, modify or cancel an order.
"""
from __future__ import annotations

import argparse
import getpass
import sys
import time
from datetime import timedelta

from . import credentials as cred


def _set_credentials() -> int:
    print("Angel One SmartAPI credentials — stored in the OS keyring only.")
    vals = {
        "api_key": getpass.getpass("API key: "),
        "client_code": input("Client code: ").strip(),
        "pin": getpass.getpass("Login PIN: "),
        "totp_secret": getpass.getpass("TOTP secret (base32, from the SmartAPI TOTP setup): "),
    }
    from .broker.totp import TotpError, totp
    try:
        totp(vals["totp_secret"])
    except TotpError as e:
        print(f"Not saved: {e}")
        return 1
    cred.store_credentials(**vals)
    print("Saved. Fields set:", ", ".join(k for k, v in cred.credentials_status().items() if v))
    return 0


def _check(symbol: str) -> int:
    from .broker.angel_http import AngelHttp
    from .broker.angel_one import AngelOneBroker
    from .broker.angel_session import AngelSession
    from .broker.instruments import InstrumentMaster
    from .broker.market_feed import MarketFeed
    from .candles import HistoricalData
    from .session import now_ist

    def step(name, fn):
        t = time.monotonic()
        try:
            out = fn()
            print(f"  OK    {name:<22} {time.monotonic() - t:5.2f}s  {out}")
            return True
        except Exception as e:   # report the class and message only
            print(f"  FAIL  {name:<22} {type(e).__name__}: {e}")
            return False

    print("Read-only Angel One check (no orders are placed).")
    inst = InstrumentMaster()
    if not step("instrument master", lambda: f"{inst.load()} NSE equities"):
        return 1
    session = AngelSession(AngelHttp())
    if not step("login (PIN + TOTP)", lambda: session.login() or session.status()["client_code"]):
        return 1
    broker = AngelOneBroker(session, inst)
    step("funds (getRMS)", lambda: f"available cash {broker.funds().available_cash:,.2f}")
    step("positions", lambda: f"{len(broker.positions())} open")
    step("holdings", lambda: f"{len(broker.holdings())} symbols")
    step("order book", lambda: f"{len(broker.order_book())} orders today")
    step("trade book", lambda: f"{len(broker.trade_book())} fills today")
    hist = HistoricalData(session, inst)
    step(f"candles {symbol} 5m", lambda: f"{len(hist.candles(symbol, 'FIVE_MINUTE', now_ist() - timedelta(days=5)))} bars")
    step(f"quote {symbol}", lambda: broker.quote(symbol))

    feed = MarketFeed(session.feed_credentials, inst)
    feed.subscribe([symbol])
    feed.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not feed.tick(symbol):
        time.sleep(0.5)
    t = feed.tick(symbol)
    print(f"  {'OK  ' if feed.connected else 'FAIL'}  websocket              {feed.health()}")
    print(f"        first tick: {t.symbol} {t.ltp} @ {t.exchange_ts:%H:%M:%S}" if t
          else "        no tick in 20 s (normal outside market hours)")
    feed.stop()
    session.logout()
    return 0


def _load_data(a) -> tuple[dict, str]:
    import json
    from .candles import parse_candles
    if a.file:
        raw = json.load(open(a.file, encoding="utf-8"))
        src = raw.get("source", f"file {a.file}")
        data = {s: parse_candles(r) for s, r in raw["data"].items() if not a.symbols or s in a.symbols}
        return data, src
    from .broker.angel_http import AngelHttp
    from .broker.angel_session import AngelSession
    from .broker.instruments import InstrumentMaster
    from .candles import HistoricalData
    from .session import now_ist
    inst = InstrumentMaster()
    inst.load()
    hist = HistoricalData(AngelSession(AngelHttp()), inst)
    start = now_ist() - timedelta(days=a.days)
    return {s: hist.candles(s, a.interval, start) for s in a.symbols}, "Angel One getCandleData"


def _bt_config(a):
    from .backtest import BacktestConfig
    return BacktestConfig(strategy=a.strategy, interval=a.interval, product=a.product,
                          initial_capital=a.capital)


def _backtest(a) -> int:
    import json
    from .backtest import run_backtest
    from .report import render_backtest
    from .session import now_ist
    from .storage import Storage
    data, src = _load_data(a)
    r = run_backtest(data, _bt_config(a))
    rid = Storage(a.db).save_backtest(r, now_ist(), src)
    print(render_backtest(r, src))
    print(f"\nStored as backtest run #{rid}.")
    return 0


def _walkforward(a) -> int:
    import json
    from .report import render_walk_forward
    from .session import now_ist
    from .storage import Storage
    from .walkforward import walk_forward
    data, src = _load_data(a)
    grid = json.loads(a.grid) if a.grid else [{}]
    w = walk_forward(data, _bt_config(a), grid, a.train_days, a.test_days, min_train_trades=a.min_train_trades)
    rid = Storage(a.db).save_walk_forward(w, now_ist(), src)
    print(render_walk_forward(w, src))
    print(f"\nStored as walk-forward run #{rid}.")
    return 0


def _analyze(a) -> int:
    from .ai_explainer import SignalExplainer, jarvis_gemini, jarvis_local_llm
    from .analysis import MarketAnalyzer
    from .storage import Storage
    data, src = _load_data(a)
    llm = {"gemini": jarvis_gemini(), "local": jarvis_local_llm(), "none": None}[a.llm]
    an = MarketAnalyzer(Storage(a.db), SignalExplainer(llm, model_name=a.llm, language=a.lang),
                        interval=a.interval)
    for sym, cs in data.items():
        out = an.analyze(sym, cs, language=a.lang)
        print(f"== {sym} ({src}) — context: {out['context']}")
        for s in out["signals"]:
            print(f"-- {s['strategy']}: {s['action']}  [{s.get('explanation_source')}]")
            print(s.get("explanation", ""))
    return 0


def _status(a) -> int:
    import json
    from .status import collect_status, render_status
    from .storage import Storage
    s = collect_status(Storage(a.db), check_keyring=not a.no_keyring, probe=a.probe)
    print(json.dumps(s, indent=2, default=str) if a.json else render_status(s))
    return 0


def _set_mode(a) -> int:
    from .config import ConfigError, TradingConfig
    from .session import now_ist
    from .storage import Storage
    st = Storage(a.db)
    raw = st.get_config("trading_config")
    try:
        cfg = TradingConfig.from_json(raw) if raw else TradingConfig()
    except ConfigError:
        cfg = TradingConfig()
    try:
        cfg.mode = a.mode
        cfg.validate()
    except ConfigError as e:
        print(f"Refused: {e}")
        return 1
    st.set_config("trading_config", cfg.to_json(), now_ist())
    st.audit(now_ist(), "cli", "config.set_mode", {"mode": cfg.mode.value})
    print(f"Mode set to {cfg.mode.value}.")
    return 0


def _replay(a) -> int:
    import json
    from .models import Mode
    from .replay import default_replay_db, replay
    from .storage import Storage
    data, src = _load_data(a)
    path = a.db or str(default_replay_db())
    if a.fresh and not a.db:
        from pathlib import Path
        Path(path).unlink(missing_ok=True)
    out = replay(data, Mode(a.mode), Storage(path), interval=a.interval, strategy=a.strategy,
                 starting_cash=a.capital)
    print(f"Replay of {src} through the real engine ({a.mode}); database {path}")
    print(json.dumps(out, indent=2))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="trading_assistant.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("set-credentials")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    st.add_argument("--probe", action="store_true", help="check Angel One hosts are reachable (no login)")
    st.add_argument("--no-keyring", action="store_true", help="do not touch the OS keyring")
    st.add_argument("--db")
    sm = sub.add_parser("set-mode")
    sm.add_argument("mode", choices=["ANALYSIS", "PAPER", "LIVE"])
    sm.add_argument("--db")
    sub.add_parser("clear-credentials")
    c = sub.add_parser("check")
    c.add_argument("symbol", nargs="?", default="SBIN")
    from .strategies import STRATEGIES
    for name in ("backtest", "walkforward", "analyze", "replay"):
        b = sub.add_parser(name)
        if name == "analyze":
            b.add_argument("symbols", nargs="+")
            b.add_argument("--lang", choices=["en", "hi"], default="en")
            b.add_argument("--llm", choices=["gemini", "local", "none"], default="gemini")
        else:
            b.add_argument("--symbols", nargs="*", default=[])
            b.add_argument("--strategy", choices=list(STRATEGIES), default="ema9_21_rsi_breakout")
            b.add_argument("--product", choices=["INTRADAY", "DELIVERY"], default="INTRADAY")
            b.add_argument("--capital", type=float, default=100_000.0)
        b.add_argument("--interval", default="FIFTEEN_MINUTE")
        b.add_argument("--days", type=int, default=60)
        b.add_argument("--file", help="JSON candle file instead of Angel One")
        b.add_argument("--db", help="trading database path (default memory/trading.db)")
        if name == "replay":
            b.add_argument("--mode", choices=["ANALYSIS", "PAPER"], default="PAPER")
            b.add_argument("--fresh", action="store_true", help="start the default replay database afresh")
        if name == "walkforward":
            b.add_argument("--train-days", type=int, default=20)
            b.add_argument("--test-days", type=int, default=10)
            b.add_argument("--min-train-trades", type=int, default=10)
            b.add_argument("--grid", help='JSON list of param dicts, e.g. \'[{}, {"reward_risk": 1.5}]\'')
    a = p.parse_args(argv)
    try:
        if a.cmd == "set-credentials":
            return _set_credentials()
        if a.cmd == "status":
            return _status(a)
        if a.cmd == "set-mode":
            return _set_mode(a)
        if a.cmd == "replay":
            return _replay(a)
        if a.cmd == "clear-credentials":
            cred.clear_credentials()
            print("Cleared.")
            return 0
        if a.cmd == "backtest":
            return _backtest(a)
        if a.cmd == "walkforward":
            return _walkforward(a)
        if a.cmd == "analyze":
            return _analyze(a)
        return _check(a.symbol)
    except cred.CredentialError as e:
        print(f"Credential error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
