/* GitHub adapter — most reliable of the four. Reads github.com/notifications
   (keep it in a pinned tab for background coverage). Each row carries the
   reason (mention, review_requested, ci_activity…), which maps cleanly to
   our item types. */
(window.__WA_ADAPTERS = window.__WA_ADAPTERS || []).push({
  source: "github",
  match: (host, path) => host === "github.com" && path.startsWith("/notifications"),
  loginCheck: () => !document.querySelector('a[href^="/login"]'),
  scan: () => {
    const items = [];
    document.querySelectorAll(".notifications-list-item").forEach((li) => {
      const link = li.querySelector("a.notification-list-item-link, a[href]");
      const titleEl = li.querySelector(".markdown-title");
      const title = titleEl ? titleEl.textContent.trim() : "";
      if (!title || !link) return;
      const reasonEl = li.querySelector(".color-fg-muted .text-small, .f6");
      const reason = (reasonEl ? reasonEl.textContent : "").toLowerCase();
      let type = "mention";
      if (reason.includes("review")) type = "review_request";
      else if (reason.includes("ci ") || reason.includes("workflow") || reason.includes("check")) type = "build_failure";
      else if (reason.includes("assign")) type = "ticket";
      else if (reason.includes("subscribed")) type = "channel_unread";
      const href = new URL(link.getAttribute("href"), location.origin).href;
      items.push({
        uid: "github:" + window.__waHash(href + title),
        type,
        title,
        url: href,
        meta: reason.trim().slice(0, 120) || "GitHub notification",
      });
    });
    return items.slice(0, 40);
  },
});
