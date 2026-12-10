# Work Assistant — security summary (for IT / team-lead review)

**What it is:** a personal, local-only notification aggregator: a Chrome
extension (loaded unpacked, Developer mode) plus a Python server bound to
`127.0.0.1:8765`, storing data in a local SQLite file.

## Data flow — nothing leaves the laptop

| Step | What moves | Where |
|------|-----------|-------|
| 1 | Page list text (titles, senders, issue keys) read by content scripts | Inside the browser |
| 2 | That text, as JSON | Browser → `http://127.0.0.1:8765` (same machine) |
| 3 | Items, user marks, mistake log | Local SQLite file in the project folder |

There are **no** calls to any external server, no telemetry, no analytics.
The only remote request the extension itself makes is to
`https://mail.google.com/mail/feed/atom` — Gmail's own unread feed, fetched
with the user's existing browser session (standard Gmail feature).

## What it cannot do

- **No credentials:** it never asks for, stores or transmits passwords,
  tokens or app passwords. It relies on sessions the user already has.
- **No actions:** content scripts only read text. The extension never
  clicks, types, replies, or changes tickets. (The requirements allow
  optional one-click actions later — they are **not implemented**.)
- **No access beyond the allow-list:** `host_permissions` is limited to
  mail.google.com, app.slack.com, *.atlassian.net, github.com and
  localhost:8765. Any other site is invisible to it.
- **Only the user's own data:** it reads the pages the user themself can
  see while logged in. It has no admin APIs and cannot see teammates' data.

## Review points for IT

- Full source is ~600 lines across a dozen files, plain JS/Python, no
  third-party packages at all (Python standard library only; no npm).
- Server binds to `127.0.0.1` (not 0.0.0.0) — unreachable from the network.
- Optional on-device AI uses Chrome's built-in Gemini Nano only (runs
  locally in the browser); if absent, the feature hides itself.
- Remove = delete the folder + remove the unpacked extension. No residue.

**Requested approvals:** (1) Chrome Developer mode / unpacked extension on a
work laptop; (2) running a localhost-only Python process; (3) confirmation
that a local-only tool of this shape is acceptable under policy.
