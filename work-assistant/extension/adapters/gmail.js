/* Gmail adapter — reads the inbox list DOM (unread rows) when a Gmail tab is
   open. The background worker ALSO polls Gmail's atom feed, so Gmail keeps
   working even with no tab open; this adapter mainly adds login/health info
   and catches what the feed shows late.
   Selectors are best-effort; if Gmail's layout changes, the health check
   will show WARN and this file needs a one-line fix. */
(window.__WA_ADAPTERS = window.__WA_ADAPTERS || []).push({
  source: "gmail",
  match: (host) => host === "mail.google.com",
  loginCheck: () => !document.querySelector('a[href*="accounts.google.com/ServiceLogin"]'),
  scan: () => {
    const items = [];
    // tr.zA = a mail row, .zE = unread
    document.querySelectorAll("tr.zA.zE").forEach((row) => {
      const subjectEl = row.querySelector(".bog");
      const senderEl = row.querySelector(".yX .yW span[email], .yX span[email], .yW span");
      const subject = subjectEl ? subjectEl.textContent.trim() : "";
      if (!subject) return;
      const sender = senderEl ? (senderEl.getAttribute("email") || senderEl.textContent.trim()) : "";
      // Gmail rows carry the same hex message id the atom feed uses — using it
      // as the uid keeps the feed poller and this adapter from double-counting.
      const idEl = row.querySelector("[data-legacy-last-message-id]");
      const msgId = idEl ? idEl.getAttribute("data-legacy-last-message-id") : "";
      const threadEl = row.querySelector("[data-legacy-thread-id]");
      const threadId = threadEl ? threadEl.getAttribute("data-legacy-thread-id") : "";
      items.push({
        uid: "gmail:" + (msgId || window.__waHash(sender + "|" + subject)),
        type: "email",
        title: subject,
        url: threadId ? "https://mail.google.com/mail/u/0/#inbox/" + threadId : "https://mail.google.com/mail/u/0/#inbox",
        meta: sender ? "from " + sender : "",
      });
    });
    return items.slice(0, 40);
  },
});
