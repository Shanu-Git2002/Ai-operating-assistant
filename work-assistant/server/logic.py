"""Priority, next-action suggestions, the mistake engine and the weekly review.
Pure rules — no AI needed. Learned weights come from the user's own marks."""
import time
from collections import Counter
from datetime import datetime

import db

# Base priority per item type (0–100). Tuned over the first weeks via marks.
BASE_PRIORITY = {
    "alert": 80,          # monitoring page for me
    "mention": 70,        # someone needs an answer from me
    "review_request": 65, # PR waiting on me
    "build_failure": 60,  # my build is red
    "ticket": 55,         # assigned work moved
    "email": 40,
    "channel_unread": 25,
}

NEXT_ACTION = {
    "alert": "Acknowledge the alert and check the service",
    "mention": "Open the thread and reply",
    "review_request": "Review the PR (or say when you will)",
    "build_failure": "Open the failed job's logs and fix or re-run",
    "ticket": "Update the ticket status or start the work",
    "email": "Read it — reply, archive or snooze",
    "channel_unread": "Skim the channel when free",
}

# How long an item may wait before it becomes a logged mistake (seconds).
MISTAKE_RULES = [
    # (type, max_age, mistake_kind, description)
    ("mention",        4 * 3600, "late_reply",          "mention unanswered > 4h"),
    ("review_request", 24 * 3600, "ignored_review",     "review request waiting > 24h"),
    ("alert",          2 * 3600, "stale_alert",         "alert not acknowledged > 2h"),
    ("build_failure",  8 * 3600, "stale_build",         "failed build untouched > 8h"),
]


def learned_adjust(weights: dict, source: str, typ: str) -> float:
    w = weights.get(f"w:{source}:{typ}")
    if not w:
        return 0.0
    # Smoothed vote: ranges roughly -12 .. +12
    return 12.0 * (w["imp"] - w["not"]) / (w["imp"] + w["not"] + 2)


def score(item: dict, weights: dict, now: int) -> float:
    base = BASE_PRIORITY.get(item["type"], 35)
    age_h = max(0, (now - item["first_seen"]) / 3600)
    age_boost = min(15, age_h * 0.5)          # waiting items slowly rise
    return round(base + learned_adjust(weights, item["source"], item["type"]) + age_boost, 1)


def decorate(items: list) -> list:
    """Attach priority + suggested next action, sort by priority."""
    weights = db.all_weights()
    now = int(time.time())
    for it in items:
        it["priority"] = score(it, weights, now)
        it["next_action"] = NEXT_ACTION.get(it["type"], "Take a look")
        it["age_min"] = (now - it["first_seen"]) // 60
    items.sort(key=lambda x: -x["priority"])
    return items


def scan_mistakes():
    """Runs periodically: anything open past its limit becomes a logged mistake."""
    now = int(time.time())
    for it in db.list_items(statuses=("new", "seen")):
        for typ, max_age, kind, desc in MISTAKE_RULES:
            if it["type"] == typ and now - it["first_seen"] > max_age:
                db.log_mistake(it["id"], kind, desc)
    # snoozed items whose snooze expired >2h ago and still not done
    for it in db.list_items(statuses=("snoozed",)):
        if it["snooze_until"] and now - it["snooze_until"] > 2 * 3600:
            db.log_mistake(it["id"], "forgotten_follow_up",
                           "snooze expired >2h ago, still not done")


def weekly_review() -> dict:
    """Patterns over the last 7 days: when and where mistakes happen."""
    mistakes = db.list_mistakes(days=7)
    by_kind = Counter(m["kind"] for m in mistakes)
    by_source = Counter(m["source"] for m in mistakes)
    by_weekday = Counter(datetime.fromtimestamp(m["ts"]).strftime("%A") for m in mistakes)
    by_hourband = Counter(
        ("morning" if 5 <= datetime.fromtimestamp(m["ts"]).hour < 12 else
         "afternoon" if 12 <= datetime.fromtimestamp(m["ts"]).hour < 17 else "evening")
        for m in mistakes)

    patterns = []
    if mistakes:
        day, n = by_weekday.most_common(1)[0]
        band, _ = by_hourband.most_common(1)[0]
        src, sn = by_source.most_common(1)[0]
        patterns.append(f"Most misses happen on {day} {band} ({n} of {len(mistakes)}).")
        patterns.append(f"{src} causes the most misses ({sn}).")
        kind, kn = by_kind.most_common(1)[0]
        patterns.append(f"Most common mistake: {kind.replace('_', ' ')} ({kn}×).")
    else:
        patterns.append("No mistakes logged this week. 🎉")

    done_marks = [m for m in _marks_last_days(7) if m["mark"] == "done"]
    return {
        "total_mistakes": len(mistakes),
        "by_kind": dict(by_kind),
        "by_source": dict(by_source),
        "by_weekday": dict(by_weekday),
        "patterns": patterns,
        "items_done": len(done_marks),
    }


def _marks_last_days(days: int):
    since = int(time.time()) - days * 86400
    with db.connect() as c:
        rows = c.execute("SELECT * FROM marks WHERE ts >= ?", (since,)).fetchall()
    return [dict(r) for r in rows]


def health_line() -> str:
    """The daily one-liner: Gmail OK | Slack WARN | ..."""
    parts = [f"{h['source'].capitalize()} {h['status'].upper()}" for h in db.get_health()]
    return " | ".join(parts) if parts else "No adapters have reported yet"
