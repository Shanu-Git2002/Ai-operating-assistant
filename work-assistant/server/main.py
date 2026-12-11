"""Work Assistant — local server. Standard library only.

Run:  python3 server/main.py        → dashboard at http://localhost:8765
Everything stays on this laptop: the extension posts here, SQLite stores here.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import db
import logic

PORT = 8765
HERE = Path(__file__).resolve().parent
DASHBOARD = HERE / "dashboard.html"


class Handler(BaseHTTPRequestHandler):
    server_version = "WorkAssistant/1.0"

    # ── helpers ───────────────────────────────────────────────────────────────
    def _cors(self):
        # The extension's background worker posts here; the dashboard is same-origin.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 2_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def log_message(self, fmt, *args):  # quieter console
        pass

    # ── routes ────────────────────────────────────────────────────────────────
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        qs = parse_qs(urlparse(self.path).query)

        if path in ("/", "/index.html"):
            body = DASHBOARD.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/items":
            self._json({"items": logic.decorate(db.list_items()),
                        "health_line": logic.health_line()})
        elif path == "/api/health":
            self._json({"health": db.get_health(), "line": logic.health_line()})
        elif path == "/api/mistakes":
            days = int(qs.get("days", ["30"])[0])
            self._json({"mistakes": db.list_mistakes(days=days)})
        elif path == "/api/review":
            self._json(logic.weekly_review())
        elif path == "/api/ping":
            self._json({"ok": True, "ts": int(time.time())})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        data = self._read_body()

        if path == "/api/ingest":
            source = str(data.get("source", ""))[:40]
            if not source:
                self._json({"error": "source required"}, 400)
                return
            new_rows = db.upsert_items(source, data.get("items", []) or [])
            h = data.get("health") or {}
            db.set_health(source, str(h.get("status", "ok"))[:10],
                          str(h.get("detail", ""))[:300])
            # Tell the extension which new items deserve a desktop notification
            notify = [r for r in new_rows
                      if logic.BASE_PRIORITY.get(r["type"], 0) >= 60][:3]
            self._json({"ok": True, "new": len(new_rows), "notify": notify})
        elif path == "/api/mark":
            item_id = int(data.get("item_id", 0))
            mark = str(data.get("mark", ""))
            hours = float(data.get("hours", 3))
            if mark not in ("important", "not_important", "done", "snooze", "seen", "dismiss"):
                self._json({"error": "bad mark"}, 400)
                return
            ok = db.mark_item(item_id, mark, hours)
            if ok and mark in ("important", "not_important"):
                it = db.get_item(item_id)
                if it:
                    db.bump_weight(it["source"], it["type"],
                                   +1 if mark == "important" else -1)
            self._json({"ok": ok})
        else:
            self._json({"error": "not found"}, 404)


def mistake_loop():
    """Every 10 minutes, turn overdue items into logged mistakes."""
    while True:
        try:
            logic.scan_mistakes()
        except Exception as e:  # never kill the thread
            print("mistake scan error:", e)
        time.sleep(600)


def main():
    db.init()
    threading.Thread(target=mistake_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"✅ Work Assistant running → http://localhost:{PORT}")
    print("   (local only — nothing leaves this machine)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
