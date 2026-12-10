/* Slack (app.slack.com) adapter — reads the sidebar for unread channels and
   mention badges. Slack's DOM uses stable-ish p-* classes; if they change,
   health shows WARN and the selectors below need a one-line fix. */
(window.__WA_ADAPTERS = window.__WA_ADAPTERS || []).push({
  source: "slack",
  match: (host) => host === "app.slack.com",
  loginCheck: () => !location.pathname.startsWith("/signin"),
  scan: () => {
    const items = [];
    document.querySelectorAll(".p-channel_sidebar__channel--unread").forEach((ch) => {
      const nameEl = ch.querySelector(".p-channel_sidebar__name");
      const name = nameEl ? nameEl.textContent.trim() : "";
      if (!name) return;
      const badge = ch.querySelector(".p-channel_sidebar__badge");
      const mentions = badge ? parseInt(badge.textContent, 10) || 0 : 0;
      items.push({
        uid: "slack:" + window.__waHash(name) + ":" + (mentions ? "m" : "u"),
        type: mentions ? "mention" : "channel_unread",
        title: (mentions ? `${mentions} mention(s) in ` : "Unread: ") + name,
        url: location.origin + location.pathname,
        meta: "Slack sidebar",
      });
    });
    return items.slice(0, 40);
  },
});
