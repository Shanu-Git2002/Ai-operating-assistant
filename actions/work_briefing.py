"""
Work briefing — bridges the local Work Assistant (if you run it) into voice.

The Work Assistant (https://github.com/Shanu-Git2002) is a separate local-only
tool: a browser extension + a localhost server that collects what needs your
attention across Gmail, Slack, Jira and GitHub, with a priority and a
suggested next action per item. This action reads its local API and answers
things like:

    "What needs my attention at work?"      → top items by priority
    "What did I miss?"                      → the mistake log
    "How was my week?"                      → the weekly review
    "Is work monitoring okay?"              → adapter health

Everything stays on this machine: the only call made is to 127.0.0.1. When the
Work Assistant isn't running, this degrades to a one-line explanation instead
of an error.
"""
from __future__ import annotations

import json
import urllib.request

_BASE = "http://127.0.0.1:8765"


def _get(path: str, timeout: float = 3.0) -> dict:
    with urllib.request.urlopen(_BASE + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _fmt_age(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} minutes"
    if minutes < 1440:
        return f"{minutes // 60} hours"
    return f"{minutes // 1440} days"


def _briefing(limit: int) -> str:
    data = _get("/api/items")
    items = data.get("items", [])
    if not items:
        return "Work inbox is clear — nothing needs your attention right now."
    top = items[:limit]
    lines = [f"{len(items)} work item(s) need attention. Top {len(top)}:"]
    for i, it in enumerate(top, 1):
        lines.append(
            f"{i}. [{it['source']}] {it['title']} — waiting {_fmt_age(it['age_min'])}. "
            f"Suggested: {it['next_action']}."
        )
    if len(items) > len(top):
        lines.append(f"…and {len(items) - len(top)} more on the dashboard.")
    health = data.get("health_line", "")
    if "WARN" in health or "LOGIN" in health or "DOWN" in health:
        lines.append(f"Note — monitoring health: {health}.")
    return "\n".join(lines)


def _mistakes() -> str:
    data = _get("/api/mistakes?days=7")
    rows = data.get("mistakes", [])
    if not rows:
        return "No logged misses in the last 7 days. Clean sheet."
    lines = [f"{len(rows)} miss(es) this week:"]
    for m in rows[:6]:
        lines.append(f"- {m['kind'].replace('_', ' ')}: {m['title']} ({m['source']})")
    return "\n".join(lines)


def _weekly() -> str:
    r = _get("/api/review")
    lines = [f"This week: {r.get('items_done', 0)} items done, "
             f"{r.get('total_mistakes', 0)} misses."]
    lines += [p for p in r.get("patterns", [])]
    return "\n".join(lines)


def _health() -> str:
    d = _get("/api/health")
    line = d.get("line", "")
    if not line or line.startswith("No adapters"):
        return ("Work monitoring is running but no adapter has reported yet — "
                "open Gmail, Slack, Jira or GitHub once in Chrome.")
    return "Work monitoring status: " + line + "."


def work_briefing_action(parameters: dict, player=None) -> str:
    p = parameters or {}
    topic = str(p.get("topic") or "briefing").strip().lower()
    limit = max(1, min(int(p.get("limit") or 5), 10))
    try:
        if topic in ("mistakes", "misses", "missed"):
            msg = _mistakes()
        elif topic in ("weekly", "review", "week"):
            msg = _weekly()
        elif topic in ("health", "status"):
            msg = _health()
        else:
            msg = _briefing(limit)
    except Exception:
        msg = ("The Work Assistant isn't running on this machine, so I can't "
               "see work notifications. Start it with: python3 main.py inside "
               "the work-assistant server folder — then ask me again.")
    print(f"[WorkBriefing] {msg.splitlines()[0]}")
    if player:
        try:
            player.show_content("WORK", msg)
        except Exception:
            pass
    return msg


TOOL = {
    "name": "work_briefing",
    "description": (
        "Summarize what needs the user's attention at WORK, read from the local "
        "Work Assistant app (Gmail, Slack, Jira, GitHub notifications with "
        "priorities and suggested next actions). Use when the user asks what's "
        "pending at work, what they missed, their weekly work review, or whether "
        "work monitoring is healthy. topic: briefing (default) | mistakes | "
        "weekly | health."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "topic": {"type": "STRING",
                      "description": "briefing (default) | mistakes | weekly | health"},
            "limit": {"type": "NUMBER",
                      "description": "How many top items to read out (default 5, max 10)"},
        },
    },
    "handler": work_briefing_action,
}
