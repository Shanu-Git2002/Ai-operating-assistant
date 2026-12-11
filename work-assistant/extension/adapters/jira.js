/* Jira Cloud (*.atlassian.net) adapter — robust approach: on whatever Jira
   page you keep open (best: "Your work" or an "Assigned to me" filter), it
   collects links that look like issues (/browse/KEY-123) with their text.
   This survives most layout changes because it keys off URLs, not classes. */
(window.__WA_ADAPTERS = window.__WA_ADAPTERS || []).push({
  source: "jira",
  match: (host) => host.endsWith(".atlassian.net"),
  loginCheck: () => !location.pathname.startsWith("/login"),
  scan: () => {
    const seen = new Set();
    const items = [];
    document.querySelectorAll('a[href*="/browse/"]').forEach((a) => {
      const m = a.getAttribute("href").match(/\/browse\/([A-Z][A-Z0-9]+-\d+)/);
      if (!m || seen.has(m[1])) return;
      seen.add(m[1]);
      const text = a.textContent.trim().slice(0, 140);
      items.push({
        uid: "jira:" + m[1],
        type: "ticket",
        title: m[1] + (text && text !== m[1] ? " — " + text : ""),
        url: new URL(a.getAttribute("href"), location.origin).href,
        meta: "Jira (visible on " + location.pathname.slice(0, 40) + ")",
      });
    });
    return items.slice(0, 40);
  },
});
