# 🧭 Work Assistant (local-only)

One place that watches your work tools **in your own browser**, shows what
needs attention with a suggested next action, reminds you about what you
missed, and keeps a log of your own mistakes — **entirely on your laptop**.
No passwords, no outside server, no cost, no dependencies.

**Covered in this MVP:** Gmail · Slack · Jira Cloud · GitHub
(every other tool is one small adapter file — see "Adding a tool").

---

## How it works

```
Chrome (sites you allow)                 Your laptop only
┌──────────────────────┐    JSON    ┌─────────────────────────┐
│ content adapters     │──────────▶│ Python server :8765     │
│ (read page text only)│  localhost │  stdlib only            │
│ background worker    │            │  SQLite (data/*.db)     │
│ (Gmail feed, notify) │◀──────────│  dashboard + API        │
└──────────────────────┘   notify   └─────────────────────────┘
```

- The extension **reads** list text from pages where you are already logged
  in. It never types, clicks or submits anything.
- The server runs on `127.0.0.1` only. Nothing is sent to the internet.
- Priority learns from your marks (⭐ Important / ▽ Not important).
- A background "mistake engine" logs: late replies (>4 h), ignored reviews
  (>24 h), stale alerts (>2 h), stale failed builds (>8 h) and forgotten
  follow-ups (snooze expired, still not done).

## Setup (5 minutes)

1. **Server** — needs only Python 3.10+:
   ```bash
   ./start.sh          # or: python3 server/main.py
   ```
   Dashboard: <http://localhost:8765>

2. **Extension** — Chrome → `chrome://extensions` → enable **Developer mode**
   → **Load unpacked** → select the `extension/` folder.

3. Open the sites once so adapters can report:
   - Gmail works in the background automatically (atom feed, your session).
   - For Slack / Jira / GitHub, keep a **pinned tab** of each open:
     Slack (any workspace view), Jira ("Your work" or an *Assigned to me*
     filter), GitHub (<https://github.com/notifications>).

4. (Optional) Auto-start the server at login:
   ```bash
   mkdir -p ~/.config/systemd/user
   cat > ~/.config/systemd/user/work-assistant.service <<EOF
   [Unit]
   Description=Work Assistant local server
   [Service]
   ExecStart=$(pwd)/start.sh
   Restart=on-failure
   [Install]
   WantedBy=default.target
   EOF
   systemctl --user enable --now work-assistant
   ```

## Daily use

- **Inbox** — everything new, sorted by priority, each with a suggested
  next action. Mark items ✓ Done, ⭐ Important, ▽ Not important, ⏰ Snooze.
- **Mistakes** — your own misses, logged automatically.
- **Weekly review** — patterns ("most misses on Monday morning…").
- **Health** — one line per tool: `Gmail OK | Slack WARN | Jira OK`.
  LOGIN = sign in again on that site. WARN = tab closed / layout changed /
  extension off. The toolbar icon shows **!** when the local server is down.
- **Role views** — Developer / Team-lead / PM filter which item types show.
- **✨ AI summary** — appears only if your Chrome has built-in on-device AI
  (Gemini Nano). Fully local; everything else works without it.

## Adding a tool (one adapter file)

Create `extension/adapters/<tool>.js`:

```js
(window.__WA_ADAPTERS = window.__WA_ADAPTERS || []).push({
  source: "mytool",
  match: (host, path) => host === "my.tool.com",
  loginCheck: () => !document.querySelector(".login-button"),
  scan: () => [...document.querySelectorAll(".list-row")].map(r => ({
    uid: "mytool:" + window.__waHash(r.textContent),
    type: "ticket",            // mention|review_request|email|ticket|alert|build_failure|channel_unread
    title: r.textContent.trim(),
    url: location.href,
    meta: "",
  })),
});
```

Then add the site to `host_permissions` + `content_scripts.matches` in
`manifest.json` and to the `js` list, and reload the extension. Done.

## When a site changes its layout

The adapter's scan returns nothing or throws → Health shows **WARN** with the
reason. Fix is usually one selector line in that adapter.

## Known limits (accepted in the requirements)

- Slack/Jira/GitHub need a pinned tab for background coverage (Gmail doesn't).
- Selectors may need a one-line fix when a site redesigns.
- Priority needs 1–2 weeks of your ⭐/▽ marks to tune itself.
- Without on-device AI, you get patterns and rules, not text understanding.

See `SECURITY-NOTE.md` for the one-page summary written for IT approval.
