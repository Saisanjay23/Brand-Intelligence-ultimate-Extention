const $ = (id) => document.getElementById(id);

async function load() {
  const { backendUrl, token, name } = await chrome.storage.local.get(["backendUrl", "token", "name"]);
  $("url").value = backendUrl || "";
  $("name").value = name || "";
  $("token").value = token || "";
  await showStatus();
}

async function showStatus() {
  const { status } = await chrome.storage.session.get("status");
  const el = $("status");
  const state = (status && status.state) || "off";
  el.className = state;
  const label = { on: "Connected", refused: "Needs the pairing token", off: "Not connected" }[state] || "Not connected";
  el.textContent = `${label}. ${(status && status.detail) || ""}`;
}

$("save").addEventListener("click", async () => {
  await chrome.storage.local.set({
    backendUrl: $("url").value.trim(), token: $("token").value.trim(), name: $("name").value.trim(),
  });
  await chrome.runtime.sendMessage({ type: "reconnect" });
  $("status").textContent = "Connecting…";
  setTimeout(showStatus, 1500);
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "session" && changes.status) showStatus();
});

load();
