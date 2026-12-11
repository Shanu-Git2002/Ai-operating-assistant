const SERVER = "http://localhost:8765";
document.getElementById("open").onclick = () => chrome.tabs.create({ url: SERVER });

(async () => {
  const list = document.getElementById("list");
  try {
    const d = await (await fetch(SERVER + "/api/health")).json();
    if (!d.health.length) { list.textContent = "No adapters have reported yet — open Gmail/Slack/Jira/GitHub once."; return; }
    list.innerHTML = d.health.map(h =>
      `<div class="row"><span class="dot ${h.status}"></span><b>${h.source}</b>
       <span class="dim">${h.status.toUpperCase()}</span></div>`).join("");
  } catch (e) {
    list.textContent = "";
    document.getElementById("err").textContent =
      "Local server is not running. Start it with:  python3 server/main.py  (in the work-assistant folder).";
  }
})();
