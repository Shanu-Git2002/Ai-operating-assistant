/* Loader: picks the adapter for this site, scans now and every 60 s,
   and relays results to the background worker (which talks to localhost).
   Content scripts only READ the page — they never click or type. */
(function () {
  // Version marker on the DOM so the running adapter version is verifiable
  // from the page itself (content scripts share the DOM with the page).
  try { document.documentElement.setAttribute("data-wa-version", chrome.runtime.getManifest().version); } catch (e) {}
  const adapters = (window.__WA_ADAPTERS || []).filter(a => a.match(location.host, location.pathname));
  if (!adapters.length) return;

  function runScan() {
    for (const a of adapters) {
      let payload;
      try {
        const login = a.loginCheck ? a.loginCheck() : true;
        if (!login) {
          payload = { source: a.source, items: [], health: { status: "login", detail: "logged out — open the site and sign in" } };
        } else {
          const items = a.scan() || [];
          payload = { source: a.source, items, health: { status: "ok", detail: items.length + " visible" } };
        }
      } catch (e) {
        payload = { source: a.source, items: [], health: { status: "warn", detail: "adapter error (layout changed?): " + e.message } };
      }
      try { chrome.runtime.sendMessage({ type: "wa-ingest", payload }); } catch (e) { /* extension reloading */ }
    }
  }

  // small stable hash for uids
  window.__waHash = function (s) {
    let h = 0;
    for (let i = 0; i < s.length; i++) { h = (h * 31 + s.charCodeAt(i)) | 0; }
    return (h >>> 0).toString(36);
  };

  setTimeout(runScan, 4000);          // let the SPA render first
  setInterval(runScan, 60_000);
})();
