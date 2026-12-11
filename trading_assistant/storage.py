"""
SQLite persistence for the trading module.

JARVIS itself stores everything as JSON files; trading needs transactional
writes and a uniqueness constraint on order tags (the last line of defence
against duplicate orders), so it gets its own SQLite file. The default path,
memory/trading.db, is already covered by the repo's `memory/*.db` ignore rule.

No credential is ever written here. Free-form details pass through redact().
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional

from .credentials import redact
from .models import (Order, OrderStatus, OrderType, Position, Purpose, Side,
                     Signal)


def default_db_path() -> Path:
    base = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent.parent)
    return base / "memory" / "trading.db"


class DuplicateOrderError(RuntimeError):
    pass


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv_config (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watchlist (
    symbol TEXT PRIMARY KEY, exchange TEXT NOT NULL DEFAULT 'NSE',
    token TEXT, added_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, symbol TEXT NOT NULL,
    action TEXT NOT NULL, entry REAL, stop_loss REAL, target REAL, risk_reward REAL,
    strategy TEXT NOT NULL, reason TEXT NOT NULL, confidence REAL,
    indicators TEXT, mode TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    tag TEXT PRIMARY KEY, broker_order_id TEXT, symbol TEXT NOT NULL,
    side TEXT NOT NULL, qty INTEGER NOT NULL, order_type TEXT NOT NULL,
    purpose TEXT NOT NULL, price REAL, trigger_price REAL, status TEXT NOT NULL,
    filled_qty INTEGER NOT NULL DEFAULT 0, avg_price REAL NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '', meta TEXT NOT NULL DEFAULT '{}', mode TEXT NOT NULL,
    charges REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS orders_status ON orders(status);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT NOT NULL, broker_order_id TEXT,
    symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL, price REAL NOT NULL,
    ts TEXT NOT NULL, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY, qty INTEGER NOT NULL, avg_price REAL NOT NULL,
    stop_loss REAL NOT NULL, target REAL NOT NULL, strategy TEXT NOT NULL,
    opened_at TEXT NOT NULL, entry_qty INTEGER NOT NULL, realized_pnl REAL NOT NULL,
    exit_value REAL NOT NULL, stop_order_tag TEXT, mode TEXT NOT NULL, exit_reason TEXT,
    gross_pnl REAL NOT NULL DEFAULT 0, charges REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, qty INTEGER NOT NULL,
    entry_price REAL NOT NULL, exit_price REAL NOT NULL, pnl REAL NOT NULL,
    gross_pnl REAL NOT NULL DEFAULT 0, charges REAL NOT NULL DEFAULT 0,
    opened_at TEXT NOT NULL, closed_at TEXT NOT NULL, exit_reason TEXT NOT NULL,
    strategy TEXT NOT NULL, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, code TEXT NOT NULL,
    severity TEXT NOT NULL, symbol TEXT, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS backtest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, kind TEXT NOT NULL,
    label TEXT NOT NULL, strategy TEXT NOT NULL, params TEXT NOT NULL, interval TEXT NOT NULL,
    product TEXT NOT NULL, symbols TEXT NOT NULL, data_start TEXT, data_end TEXT,
    trade_start TEXT, config TEXT NOT NULL, data_source TEXT NOT NULL,
    data_fingerprint TEXT NOT NULL, metrics TEXT NOT NULL, extra TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS backtest_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES backtest_runs(id),
    fold INTEGER, symbol TEXT NOT NULL, entry_ts TEXT NOT NULL, exit_ts TEXT NOT NULL,
    qty INTEGER NOT NULL, entry_price REAL NOT NULL, exit_price REAL NOT NULL, stop REAL,
    target REAL, gross_pnl REAL NOT NULL, charges REAL NOT NULL, net_pnl REAL NOT NULL,
    exit_reason TEXT NOT NULL, bars_held INTEGER NOT NULL, r_multiple REAL);
CREATE TABLE IF NOT EXISTS backtest_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES backtest_runs(id),
    fold INTEGER, ts TEXT NOT NULL, symbol TEXT NOT NULL, action TEXT NOT NULL, entry REAL,
    stop REAL, target REAL, rr REAL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ai_explanations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, signal_id INTEGER,
    symbol TEXT NOT NULL, action TEXT NOT NULL, strategy TEXT NOT NULL, source TEXT NOT NULL,
    model TEXT, language TEXT NOT NULL, text TEXT NOT NULL, rejected_reason TEXT,
    facts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, detail TEXT NOT NULL);
"""


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _dt(s: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(s) if s else None


class Storage:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else default_db_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False,
                                   isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive column migrations for databases created by earlier phases."""
        wanted = {"positions": {"exit_reason": "TEXT", "gross_pnl": "REAL NOT NULL DEFAULT 0",
                                "charges": "REAL NOT NULL DEFAULT 0"},
                  "orders": {"charges": "REAL NOT NULL DEFAULT 0"},
                  "trades": {"gross_pnl": "REAL NOT NULL DEFAULT 0", "charges": "REAL NOT NULL DEFAULT 0"}}
        for table, cols in wanted.items():
            have = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _exec(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, tuple(params))

    def _all(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, tuple(params)).fetchall()

    # ── config ────────────────────────────────────────────────────────────
    def get_config(self, key: str) -> Optional[str]:
        rows = self._all("SELECT value FROM kv_config WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_config(self, key: str, value: str, now: datetime) -> None:
        self._exec("INSERT INTO kv_config(key,value,updated_at) VALUES(?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                   "updated_at=excluded.updated_at", (key, value, _iso(now)))

    # ── watchlist ─────────────────────────────────────────────────────────
    def set_watchlist(self, symbols: Iterable[str], now: datetime, exchange: str = "NSE") -> None:
        syms = sorted({s.strip().upper() for s in symbols if s and s.strip()})
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute("DELETE FROM watchlist")
                self._db.executemany(
                    "INSERT INTO watchlist(symbol,exchange,added_at) VALUES(?,?,?)",
                    [(s, exchange, _iso(now)) for s in syms])
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def get_watchlist(self) -> list[str]:
        return [r["symbol"] for r in self._all("SELECT symbol FROM watchlist ORDER BY symbol")]

    # ── signals ───────────────────────────────────────────────────────────
    def record_signal(self, s: Signal, mode: str, now: datetime) -> int:
        cur = self._exec(
            "INSERT INTO signals(ts,symbol,action,entry,stop_loss,target,risk_reward,"
            "strategy,reason,confidence,indicators,mode,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_iso(s.ts), s.symbol, s.action.value, s.entry, s.stop_loss, s.target,
             s.risk_reward, s.strategy, s.reason, s.confidence,
             json.dumps(s.indicators), mode, _iso(now)))
        return int(cur.lastrowid)

    def recent_signals(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._all(
            "SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,))]

    # ── orders ────────────────────────────────────────────────────────────
    def insert_order(self, o: Order, mode: str) -> None:
        """Raises DuplicateOrderError if this tag was ever used before."""
        try:
            self._exec(
                "INSERT INTO orders(tag,broker_order_id,symbol,side,qty,order_type,purpose,"
                "price,trigger_price,status,filled_qty,avg_price,message,meta,mode,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (o.tag, o.broker_order_id, o.symbol, o.side.value, o.qty, o.order_type.value,
                 o.purpose.value, o.price, o.trigger_price, o.status.value, o.filled_qty,
                 o.avg_price, o.message, json.dumps(o.meta), mode, _iso(o.created_at),
                 _iso(o.updated_at)))
        except sqlite3.IntegrityError:
            raise DuplicateOrderError(f"Order tag {o.tag} already exists") from None

    def update_order(self, o: Order) -> None:
        self._exec(
            "UPDATE orders SET broker_order_id=?, status=?, qty=?, filled_qty=?, avg_price=?, "
            "price=?, trigger_price=?, message=?, updated_at=?, charges=? WHERE tag=?",
            (o.broker_order_id, o.status.value, o.qty, o.filled_qty, o.avg_price, o.price,
             o.trigger_price, o.message, _iso(o.updated_at), round(o.charges, 4), o.tag))

    @staticmethod
    def _order(r: sqlite3.Row) -> Order:
        return Order(tag=r["tag"], symbol=r["symbol"], side=Side(r["side"]), qty=r["qty"],
                     order_type=OrderType(r["order_type"]), purpose=Purpose(r["purpose"]),
                     status=OrderStatus(r["status"]), broker_order_id=r["broker_order_id"],
                     filled_qty=r["filled_qty"], avg_price=r["avg_price"], price=r["price"],
                     trigger_price=r["trigger_price"], message=r["message"],
                     created_at=_dt(r["created_at"]), updated_at=_dt(r["updated_at"]),
                     meta=json.loads(r["meta"] or "{}"), charges=r["charges"])

    def get_order(self, tag: str) -> Optional[Order]:
        rows = self._all("SELECT * FROM orders WHERE tag=?", (tag,))
        return self._order(rows[0]) if rows else None

    def has_tag(self, tag: str) -> bool:
        return bool(self._all("SELECT 1 FROM orders WHERE tag=?", (tag,)))

    def active_orders(self) -> list[Order]:
        terminal = tuple(s.value for s in OrderStatus if s.terminal)
        rows = self._all(f"SELECT * FROM orders WHERE status NOT IN ({','.join('?'*len(terminal))}) "
                         "ORDER BY created_at", terminal)
        return [self._order(r) for r in rows]

    def orders(self, limit: int = 100) -> list[Order]:
        return [self._order(r) for r in self._all(
            "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,))]

    # ── executions ────────────────────────────────────────────────────────
    def record_execution(self, o: Order, qty: int, price: float, ts: datetime, mode: str) -> None:
        self._exec("INSERT INTO executions(tag,broker_order_id,symbol,side,qty,price,ts,mode) "
                   "VALUES(?,?,?,?,?,?,?,?)",
                   (o.tag, o.broker_order_id, o.symbol, o.side.value, qty, price, _iso(ts), mode))

    def executions(self, tag: Optional[str] = None) -> list[dict]:
        if tag:
            return [dict(r) for r in self._all("SELECT * FROM executions WHERE tag=? ORDER BY id", (tag,))]
        return [dict(r) for r in self._all("SELECT * FROM executions ORDER BY id")]

    # ── positions ─────────────────────────────────────────────────────────
    def upsert_position(self, p: Position, mode: str) -> None:
        self._exec(
            "INSERT INTO positions(symbol,qty,avg_price,stop_loss,target,strategy,opened_at,"
            "entry_qty,realized_pnl,exit_value,stop_order_tag,mode,exit_reason,gross_pnl,charges) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(symbol) DO UPDATE SET qty=excluded.qty, avg_price=excluded.avg_price, "
            "stop_loss=excluded.stop_loss, target=excluded.target, entry_qty=excluded.entry_qty, "
            "realized_pnl=excluded.realized_pnl, exit_value=excluded.exit_value, "
            "stop_order_tag=excluded.stop_order_tag, exit_reason=excluded.exit_reason, "
            "gross_pnl=excluded.gross_pnl, charges=excluded.charges",
            (p.symbol, p.qty, p.avg_price, p.stop_loss, p.target, p.strategy, _iso(p.opened_at),
             p.entry_qty, p.realized_pnl, p.exit_value, p.stop_order_tag, mode, p.exit_reason,
             p.gross_pnl, p.charges))

    def delete_position(self, symbol: str) -> None:
        self._exec("DELETE FROM positions WHERE symbol=?", (symbol,))

    def positions(self) -> dict[str, Position]:
        out = {}
        for r in self._all("SELECT * FROM positions"):
            out[r["symbol"]] = Position(
                symbol=r["symbol"], qty=r["qty"], avg_price=r["avg_price"],
                stop_loss=r["stop_loss"], target=r["target"], strategy=r["strategy"],
                opened_at=_dt(r["opened_at"]), entry_qty=r["entry_qty"],
                realized_pnl=r["realized_pnl"], exit_value=r["exit_value"],
                stop_order_tag=r["stop_order_tag"], exit_reason=r["exit_reason"],
                gross_pnl=r["gross_pnl"], charges=r["charges"])
        return out

    # ── trades / P&L ──────────────────────────────────────────────────────
    def record_trade(self, p: Position, closed_at: datetime, exit_reason: str, mode: str) -> None:
        exit_qty = p.entry_qty or 1
        self._exec(
            "INSERT INTO trades(symbol,qty,entry_price,exit_price,pnl,gross_pnl,charges,opened_at,"
            "closed_at,exit_reason,strategy,mode) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (p.symbol, p.entry_qty, p.avg_price, round(p.exit_value / exit_qty, 4),
             # net is derived from the rounded parts, so gross − charges = net exactly
             round(round(p.gross_pnl, 2) - round(p.charges, 2), 2), round(p.gross_pnl, 2), round(p.charges, 2),
             _iso(p.opened_at), _iso(closed_at), exit_reason, p.strategy, mode))

    def trades(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))]

    def pnl_summary(self, day: Optional[date] = None) -> dict:
        """Realised gross / charges / net — closed trades plus what open
        positions have already booked (entry charges, partial exits).
        `day` limits closed trades to those closed on that date."""
        where, args = ("WHERE substr(closed_at,1,10)=?", (day.isoformat(),)) if day else ("", ())
        t = self._all(f"SELECT COUNT(*) AS n, COALESCE(SUM(gross_pnl),0) AS g, COALESCE(SUM(charges),0) AS c, "
                      f"COALESCE(SUM(pnl),0) AS p FROM trades {where}", args)[0]
        o = self._all("SELECT COALESCE(SUM(gross_pnl),0) AS g, COALESCE(SUM(charges),0) AS c, "
                      "COALESCE(SUM(realized_pnl),0) AS p FROM positions")[0]
        return {"closed_trades": t["n"], "gross_pnl": round(t["g"] + o["g"], 2),
                "charges": round(t["c"] + o["c"], 2), "net_pnl": round(t["p"] + o["p"], 2)}

    def realized_pnl_on(self, day: date) -> float:
        closed = self._all("SELECT COALESCE(SUM(pnl),0) AS s FROM trades WHERE substr(closed_at,1,10)=?",
                           (day.isoformat(),))[0]["s"]
        partial = self._all("SELECT COALESCE(SUM(realized_pnl),0) AS s FROM positions")[0]["s"]
        return float(closed) + float(partial)

    # ── risk events / audit ───────────────────────────────────────────────
    def risk_event(self, now: datetime, code: str, detail, severity: str = "WARN",
                   symbol: Optional[str] = None) -> None:
        self._exec("INSERT INTO risk_events(ts,code,severity,symbol,detail) VALUES(?,?,?,?,?)",
                   (_iso(now), code, severity, symbol, json.dumps(redact(detail), default=str)))

    def risk_events(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM risk_events ORDER BY id DESC LIMIT ?", (limit,))]

    def audit(self, now: datetime, actor: str, action: str, detail=None) -> None:
        self._exec("INSERT INTO audit_log(ts,actor,action,detail) VALUES(?,?,?,?)",
                   (_iso(now), actor, action, json.dumps(redact(detail or {}), default=str)))

    def audit_log(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]

    # ── backtests (HYPOTHETICAL — kept apart from orders/trades) ──────────
    def _insert_run(self, now, kind, label, strategy, params, interval, product, symbols,
                    data_start, data_end, trade_start, config, data_source, fp, metrics, extra) -> int:
        cur = self._exec(
            "INSERT INTO backtest_runs(created_at,kind,label,strategy,params,interval,product,symbols,"
            "data_start,data_end,trade_start,config,data_source,data_fingerprint,metrics,extra) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_iso(now), kind, label, strategy, json.dumps(params), interval, product, json.dumps(symbols),
             _iso(data_start), _iso(data_end), _iso(trade_start), json.dumps(config, default=str),
             data_source, fp, json.dumps(metrics, default=str), json.dumps(extra, default=str)))
        return int(cur.lastrowid)

    def _insert_bt_rows(self, run_id: int, fold, trades, signals) -> None:
        with self._lock:
            self._db.executemany(
                "INSERT INTO backtest_trades(run_id,fold,symbol,entry_ts,exit_ts,qty,entry_price,exit_price,"
                "stop,target,gross_pnl,charges,net_pnl,exit_reason,bars_held,r_multiple) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(run_id, fold, t.symbol, _iso(t.entry_ts), _iso(t.exit_ts), t.qty, t.entry_price,
                  t.exit_price, t.stop, t.target, t.gross_pnl, t.charges, t.net_pnl, t.exit_reason,
                  t.bars_held, t.r_multiple) for t in trades])
            self._db.executemany(
                "INSERT INTO backtest_signals(run_id,fold,ts,symbol,action,entry,stop,target,rr,reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                [(run_id, fold, _iso(g["ts"]), g["symbol"], g["action"], g["entry"], g["stop"],
                  g["target"], g["rr"], g["reason"]) for g in signals])

    def save_backtest(self, result, now: datetime, data_source: str) -> int:
        cfg = result.config
        run_id = self._insert_run(
            now, "backtest", result.label, cfg.strategy, result.params, cfg.interval, cfg.product,
            result.symbols, result.data_start, result.data_end, result.trade_start, cfg.to_dict(),
            data_source, result.data_fingerprint, result.metrics,
            {"signal_counts": result.signal_counts, "missed_entries": result.missed_entries})
        self._insert_bt_rows(run_id, None, result.trades, result.signals)
        return run_id

    def save_walk_forward(self, wf, now: datetime, data_source: str, kind: str = "walk_forward") -> int:
        if kind not in ("walk_forward", "holdout"):
            raise ValueError(f"bad kind {kind}")
        cfg = wf.base
        folds = [{"index": f.index, "train": [f.train_start.isoformat(), f.train_end.isoformat()],
                  "test": [f.test_start.isoformat(), f.test_end.isoformat()],
                  "chosen_params": f.chosen_params, "selection_reason": f.selection_reason,
                  "train_metrics": f.train_metrics, "test_metrics": f.test_metrics,
                  "candidates": f.candidates} for f in wf.folds]
        first = wf.folds[0]
        last = wf.folds[-1]
        run_id = self._insert_run(
            now, kind, wf.label, cfg.strategy, {"grid": wf.grid}, cfg.interval, cfg.product,
            wf.symbols, datetime.combine(first.train_start, datetime.min.time()),
            datetime.combine(last.test_end, datetime.min.time()),
            datetime.combine(first.test_start, datetime.min.time()), cfg.to_dict(), data_source,
            wf.data_fingerprint, wf.oos_metrics,
            {"folds": folds, "in_sample_mean": wf.is_metrics_mean, "degradation": wf.degradation,
             "param_stability": wf.param_stability})
        for f in wf.folds:
            self._insert_bt_rows(run_id, f.index, f.test_trades, f.test_signals)
        return run_id

    @staticmethod
    def _run(r) -> dict:
        d = dict(r)
        for k in ("params", "symbols", "config", "metrics", "extra"):
            d[k] = json.loads(d[k])
        return d

    def get_backtest(self, run_id: int) -> Optional[dict]:
        rows = self._all("SELECT * FROM backtest_runs WHERE id=?", (run_id,))
        return self._run(rows[0]) if rows else None

    def latest_backtest(self, kind: str, strategy: str, interval: str) -> Optional[dict]:
        rows = self._all("SELECT * FROM backtest_runs WHERE kind=? AND strategy=? AND interval=? "
                         "ORDER BY id DESC LIMIT 1", (kind, strategy, interval))
        return self._run(rows[0]) if rows else None

    def list_backtests(self, limit: int = 50) -> list[dict]:
        return [self._run(r) for r in self._all("SELECT * FROM backtest_runs ORDER BY id DESC LIMIT ?",
                                                (limit,))]

    def backtest_trades(self, run_id: int) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM backtest_trades WHERE run_id=? ORDER BY id",
                                           (run_id,))]

    def backtest_signals(self, run_id: int) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM backtest_signals WHERE run_id=? ORDER BY id",
                                           (run_id,))]

    # ── AI explanations ──────────────────────────────────────────────────
    def save_explanation(self, now: datetime, signal_id: Optional[int], exp, facts: dict) -> int:
        cur = self._exec(
            "INSERT INTO ai_explanations(created_at,signal_id,symbol,action,strategy,source,model,"
            "language,text,rejected_reason,facts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (_iso(now), signal_id, exp.symbol, exp.action, exp.strategy, exp.source, exp.model,
             exp.language, exp.text, exp.rejected_reason, json.dumps(facts, default=str)))
        return int(cur.lastrowid)

    def explanations(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM ai_explanations ORDER BY id DESC LIMIT ?",
                                           (limit,))]
