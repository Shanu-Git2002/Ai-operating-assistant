/* Background worker:
   1. Relays adapter scans from content scripts to the local server
      (so pages never need CORS/private-network setup).
   2. Polls Gmail's atom feed every 2 min using your existing session —
      true background coverage for mail even with no Gmail tab open.
   3. Desktop notifications for new high-priority items.
   Everything goes ONLY to http://localhost:8765 — never to the internet. */

const SERVER = "http://localhost:8765";

async function ingest(payload) {
  try {
    const r = await fetch(SERVER + "/api/ingest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (d.notify && d.notify.length) notify(d.notify);
    setBadgeOk(true);
  } catch (e) {
    setBadgeOk(false); // local server down — popup explains
  }
}

function notify(rows) {
  for (const r of rows) {
    chrome.notifications.create("wa-" + r.id, {
      type: "basic",
      iconUrl: "icon.png",
      title: `${r.source}: ${r.type.replace("_", " ")}`,
      message: r.title.slice(0, 120),
      priority: 1,
    });
  }
}

function setBadgeOk(ok) {
  chrome.action.setBadgeText({ text: ok ? "" : "!" });
  if (!ok) chrome.action.setBadgeBackgroundColor({ color: "#f87171" });
}

chrome.notifications.onClicked.addListener(() => {
  chrome.tabs.create({ url: SERVER });
});

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "wa-ingest" && msg.payload) ingest(msg.payload);
});

/* ── Gmail atom feed (background, uses your logged-in session) ──────────── */
function decodeEntities(s) {
  return s.replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">")
          .replace(/&quot;/g, '"').replace(/&#39;/g, "'");
}

async function pollGmailFeed() {
  try {
    const r = await fetch("https://mail.google.com/mail/feed/atom", { credentials: "include" });
    if (r.status === 401 || r.url.includes("accounts.google.com")) {
      return ingest({ source: "gmail", items: [], health: { status: "login", detail: "Gmail session expired — open mail.google.com and sign in" } });
    }
    const xml = await r.text();
    const items = [];
    const entryRe = /<entry>([\s\S]*?)<\/entry>/g;
    let m;
    while ((m = entryRe.exec(xml)) && items.length < 40) {
      const e = m[1];
      const title = decodeEntities((e.match(/<title>([\s\S]*?)<\/title>/) || [])[1] || "").trim();
      const from = decodeEntities((e.match(/<name>([\s\S]*?)<\/name>/) || [])[1] || "").trim();
      const link = ((e.match(/<link[^>]*href="([^"]*)"/) || [])[1] || "").replace(/&amp;/g, "&");
      const idm = link.match(/message_id=([a-f0-9]+)/);
      if (!title && !from) continue;
      items.push({
        uid: "gmail:" + (idm ? idm[1] : title + "|" + from).slice(0, 80),
        type: "email",
        title: title || "(no subject)",
        url: link || "https://mail.google.com",
        meta: from ? "from " + from : "",
      });
    }
    ingest({ source: "gmail", items, health: { status: "ok", detail: items.length + " unread (feed)" } });
  } catch (e) {
    ingest({ source: "gmail", items: [], health: { status: "warn", detail: "feed fetch failed: " + e.message } });
  }
}

chrome.alarms.create("gmail-feed", { periodInMinutes: 2 });
chrome.alarms.create("server-ping", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === "gmail-feed") pollGmailFeed();
  if (a.name === "server-ping") fetch(SERVER + "/api/ping").then(() => setBadgeOk(true)).catch(() => setBadgeOk(false));
});
pollGmailFeed();
