"""
One read-only status snapshot of the trading assistant, for the CLI (and
later the dashboard). It never reads a credential VALUE — only whether each
keyring field is set — and never sends anything to the broker. With
probe=True it checks that Angel One's hosts are reachable over verified TLS,
without logging in or sending a request.
"""
from __future__ import annotations

import socket
import ssl
from typing import Optional

from . import LIVE_TRADING_ENABLED
from .compliance import live_blockers
from .config import ConfigError, LiveTradingDisabled, TradingConfig
from .kill_switch import KillSwitch
from .storage import Storage

ANGEL_HOSTS = ("apiconnect.angelone.in", "smartapisocket.angelone.in")


def _mode(storage: Storage) -> dict:
    raw = storage.get_config("trading_config")
    if raw is None:
        return {"mode": "ANALYSIS", "source": "default (no saved configuration)", "watchlist": []}
    try:
        cfg = TradingConfig.from_json(raw)
        return {"mode": cfg.mode.value, "source": "saved configuration", "watchlist": cfg.watchlist}
    except LiveTradingDisabled:
        return {"mode": "LIVE requested — REFUSED (disabled in this build)", "source": "saved configuration",
                "watchlist": []}
    except (ConfigError, ValueError, KeyError, TypeError):
        return {"mode": "UNREADABLE — treated as ANALYSIS", "source": "saved configuration", "watchlist": []}


def _credentials(check_keyring: bool) -> dict:
    if not check_keyring:
        return {"checked": False, "note": "keyring not checked (--no-keyring)"}
    try:
        import keyring
        from . import credentials as cred
        kr = keyring.get_keyring()
        backend = f"{type(kr).__module__}.{type(kr).__name__}"
        fields = cred.credentials_status()
        return {"checked": True, "backend": backend, "fields": fields, "complete": all(fields.values())}
    except Exception as e:     # insecure backend, locked keyring, no D-Bus …
        return {"checked": True, "backend": None, "fields": None, "complete": False,
                "error": f"{type(e).__name__}: {str(e)[:120]}"}


def _probe(timeout: float = 5.0) -> dict:
    ctx = ssl.create_default_context()
    out = {}
    for host in ANGEL_HOSTS:
        try:
            with socket.create_connection((host, 443), timeout=timeout) as s, \
                    ctx.wrap_socket(s, server_hostname=host) as t:
                out[host] = f"reachable ({t.version()}, certificate verified)"
        except Exception as e:
            out[host] = f"unreachable: {type(e).__name__}"
    return out


def collect_status(storage: Storage, *, check_keyring: bool = True, probe: bool = False) -> dict:
    mode = _mode(storage)
    creds = _credentials(check_keyring)
    in_paper = mode["mode"] == "PAPER"
    counts = {
        "signals": storage._all("SELECT COUNT(*) AS n FROM signals")[0]["n"],
        "orders_total": storage._all("SELECT COUNT(*) AS n FROM orders")[0]["n"],
        "orders_active": len(storage.active_orders()),
        "open_positions": len(storage.positions()),
        "closed_trades": storage._all("SELECT COUNT(*) AS n FROM trades")[0]["n"],
        "backtest_runs": storage._all("SELECT COUNT(*) AS n FROM backtest_runs")[0]["n"],
    }
    return {
        "database": str(storage.path),
        "mode": mode,
        "kill_switch": KillSwitch(storage).status(),
        "broker": {
            "angel_one_session": "not connected — the CLI holds no session (tokens live only in a running process)",
            "angel_one_access": "read-only (funds, positions, holdings, books, quotes, candles, live feed)",
            "reachability": _probe() if probe else "not probed (use --probe)",
        },
        "credentials": creds,
        "order_placement": {
            "real_broker_orders": "DISABLED",
            "why": [f"LIVE_TRADING_ENABLED = {LIVE_TRADING_ENABLED}",
                    "config refuses mode LIVE",
                    "engine refuses any non-paper broker",
                    "AngelOneBroker.place/modify/cancel raise LiveTradingDisabled",
                    "HTTP client has no order routes"],
            "simulated_paper_orders": ("ENABLED (PaperBroker, no money involved)" if in_paper
                                       else "none — ANALYSIS mode places no orders of any kind"),
        },
        "live_blockers": live_blockers(),
        "activity": counts,
    }


def render_status(s: dict) -> str:
    c = s["credentials"]
    if not c["checked"]:
        cred_line = c["note"]
    elif c.get("error"):
        cred_line = f"unavailable — {c['error']}"
    else:
        cred_line = (f"{c['backend']}: " + ", ".join(f"{k} {'set' if v else 'not set'}"
                                                     for k, v in c["fields"].items()))
    ks = s["kill_switch"]
    reach = s["broker"]["reachability"]
    reach = reach if isinstance(reach, str) else "; ".join(f"{h}: {v}" for h, v in reach.items())
    a = s["activity"]
    lines = [
        "Trading assistant status",
        "========================",
        f"Mode                 : {s['mode']['mode']}  ({s['mode']['source']})",
        f"Watchlist            : {', '.join(s['mode']['watchlist']) or '—'}",
        f"Kill switch          : {'ENGAGED — ' + str(ks.get('reason')) if ks.get('engaged') else 'not engaged'}",
        f"Real broker orders   : {s['order_placement']['real_broker_orders']}",
        f"Simulated orders     : {s['order_placement']['simulated_paper_orders']}",
        f"Angel One session    : {s['broker']['angel_one_session']}",
        f"Angel One access     : {s['broker']['angel_one_access']}",
        f"Angel One reachable  : {reach}",
        f"Credentials (keyring): {cred_line}",
        f"Database             : {s['database']}",
        f"Activity             : {a['signals']} signals, {a['orders_total']} orders "
        f"({a['orders_active']} active), {a['open_positions']} open positions, "
        f"{a['closed_trades']} closed trades, {a['backtest_runs']} backtest runs",
        "LIVE trading blockers:",
        *[f"  - {b}" for b in s["live_blockers"]],
        "Why real orders are impossible:",
        *[f"  - {w}" for w in s["order_placement"]["why"]],
    ]
    return "\n".join(lines)
