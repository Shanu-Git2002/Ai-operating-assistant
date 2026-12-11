"""SQLite layer — standard library only. One connection per call, WAL mode."""
import json
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "assistant.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY,
    uid         TEXT UNIQUE NOT NULL,       -- stable id from the adapter
    source      TEXT NOT NULL,              -- gmail | slack | jira | github | ...
    type        TEXT NOT NULL,              -- mention | review_request | email | ticket | build_failure | alert | channel_unread
    title       TEXT NOT NULL,
    url         TEXT DEFAULT '',
    meta        TEXT DEFAULT '',            -- free text: sender, repo, channel...
    status      TEXT DEFAULT 'new',         -- new | seen | done | snoozed | dismissed
    snooze_until INTEGER DEFAULT 0,
    first_seen  INTEGER NOT NULL,
    updated     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS marks (
    id      INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL,
    mark    TEXT NOT NULL,                  -- important | not_important | done | snooze | seen | dismiss
    ts      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mistakes (
    id      INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL,
    kind    TEXT NOT NULL,                  -- late_reply | ignored_review | forgotten_follow_up | stale_alert
    detail  TEXT DEFAULT '',
    ts      INTEGER NOT NULL,
    UNIQUE(item_id, kind)
);
CREATE TABLE IF NOT EXISTS health (
    source  TEXT PRIMARY KEY,
    status  TEXT NOT NULL,                  -- ok | warn | login | down
    detail  TEXT DEFAULT '',
    ts      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS prefs (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init():
    with connect() as c:
        c.executescript(SCHEMA)


def now() -> int:
    return int(time.time())


# ── items ─────────────────────────────────────────────────────────────────────

def upsert_items(source: str, items: list) -> list:
    """Insert new items / refresh existing ones. Returns the truly-new rows."""
    new_rows = []
    ts = now()
    with connect() as c:
        for it in items:
            uid = str(it.get("uid", ""))[:300]
            if not uid:
                continue
            row = c.execute("SELECT id, status FROM items WHERE uid=?", (uid,)).fetchone()
            if row:
                url = str(it.get("url", ""))[:1000]
                c.execute("UPDATE items SET updated=?, title=?, meta=?, "
                          "url=CASE WHEN ?<>'' THEN ? ELSE url END WHERE id=?",
                          (ts, str(it.get("title", ""))[:500], str(it.get("meta", ""))[:500],
                           url, url, row["id"]))
            else:
                cur = c.execute(
                    "INSERT INTO items (uid, source, type, title, url, meta, first_seen, updated) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (uid, source, str(it.get("type", "email"))[:40],
                     str(it.get("title", "(no title)"))[:500],
                     str(it.get("url", ""))[:1000],
                     str(it.get("meta", ""))[:500], ts, ts))
                new_rows.append({"id": cur.lastrowid, "source": source,
                                 "type": it.get("type", "email"),
                                 "title": it.get("title", "")})
    return new_rows


def list_items(statuses=("new", "seen", "snoozed")):
    ts = now()
    with connect() as c:
        qmarks = ",".join("?" * len(statuses))
        rows = c.execute(
            f"SELECT * FROM items WHERE status IN ({qmarks}) "
            "AND (status != 'snoozed' OR snooze_until <= ?) "
            "ORDER BY updated DESC LIMIT 400", (*statuses, ts)).fetchall()
    return [dict(r) for r in rows]


def mark_item(item_id: int, mark: str, snooze_hours: float = 3) -> bool:
    ts = now()
    status_map = {"done": "done", "dismiss": "dismissed", "seen": "seen", "snooze": "snoozed"}
    with connect() as c:
        row = c.execute("SELECT id, status FROM items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return False
        c.execute("INSERT INTO marks (item_id, mark, ts) VALUES (?,?,?)", (item_id, mark, ts))
        if mark in status_map:
            # 'seen' never downgrades an item the user already finished
            if mark == "seen" and row["status"] not in ("new",):
                pass
            else:
                c.execute("UPDATE items SET status=?, updated=?, snooze_until=? WHERE id=?",
                          (status_map[mark], ts,
                           ts + int(snooze_hours * 3600) if mark == "snooze" else 0, item_id))
    return True


def get_item(item_id: int):
    with connect() as c:
        row = c.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    return dict(row) if row else None


# ── learned weights ───────────────────────────────────────────────────────────

def bump_weight(source: str, typ: str, delta: int):
    key = f"w:{source}:{typ}"
    with connect() as c:
        row = c.execute("SELECT value FROM prefs WHERE key=?", (key,)).fetchone()
        val = json.loads(row["value"]) if row else {"imp": 0, "not": 0}
        if delta > 0:
            val["imp"] += 1
        else:
            val["not"] += 1
        c.execute("INSERT INTO prefs (key, value) VALUES (?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(val)))


def all_weights() -> dict:
    with connect() as c:
        rows = c.execute("SELECT key, value FROM prefs WHERE key LIKE 'w:%'").fetchall()
    return {r["key"]: json.loads(r["value"]) for r in rows}


# ── mistakes ──────────────────────────────────────────────────────────────────

def log_mistake(item_id: int, kind: str, detail: str):
    with connect() as c:
        c.execute("INSERT OR IGNORE INTO mistakes (item_id, kind, detail, ts) VALUES (?,?,?,?)",
                  (item_id, kind, detail, now()))


def list_mistakes(days: int = 30):
    since = now() - days * 86400
    with connect() as c:
        rows = c.execute(
            "SELECT m.*, i.title, i.source, i.type, i.url FROM mistakes m "
            "JOIN items i ON i.id = m.item_id WHERE m.ts >= ? ORDER BY m.ts DESC LIMIT 300",
            (since,)).fetchall()
    return [dict(r) for r in rows]


# ── health ────────────────────────────────────────────────────────────────────

def set_health(source: str, status: str, detail: str = ""):
    with connect() as c:
        c.execute("INSERT INTO health (source, status, detail, ts) VALUES (?,?,?,?) "
                  "ON CONFLICT(source) DO UPDATE SET status=excluded.status, "
                  "detail=excluded.detail, ts=excluded.ts",
                  (source, status, detail[:300], now()))


def get_health(stale_after: int = 900) -> list:
    ts = now()
    with connect() as c:
        rows = c.execute("SELECT * FROM health ORDER BY source").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if ts - d["ts"] > stale_after and d["status"] == "ok":
            d["status"] = "warn"
            d["detail"] = f"no update for {(ts - d['ts']) // 60} min (tab closed? extension off?)"
        out.append(d)
    return out
