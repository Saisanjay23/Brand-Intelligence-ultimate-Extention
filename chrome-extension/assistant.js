"use strict";

const byId = (id) => document.getElementById(id);
const input = byId("command");
const statusLine = byId("status");
const transcript = byId("transcript");
const commandButtons = document.querySelectorAll(".command-area button");
const commands = new Map([
  ["outline", "outline"], ["headings", "outline"], ["links", "links"],
  ["scroll up", "scrollUp"], ["scroll down", "scrollDown"], ["help", "help"],
  ["read", "read"], ["summarize", "summarize"],
]);
const instructions = [
  "read — show readable passages from the page",
  "outline or headings — list page headings",
  "links — list page links",
  "find <text> — locate words on the page",
  "scroll up or scroll down — move one step",
  "summarize — summarize page text using on-device AI",
  "ask <question> or type your request in your own words — ask about page text using on-device AI",
];
let windowId;
let target = null;
let task = null;
let refreshVersion = 0;

function parseCommand(text) {
  const name = commands.get(text.toLowerCase().replace(/\s+/g, " "));
  if (name) return {name};
  const find = /^find\s+(.+)$/i.exec(text);
  if (find) {
    if (find[1].length > 240) throw new Error("Use up to 240 characters after find.");
    return {name: "find", query: find[1]};
  }
  const ask = /^ask\s+(.+)$/i.exec(text);
  if (ask) return {name: "ask", query: ask[1]};
  if (/^find$/i.test(text)) throw new Error("Type find followed by the words to locate.");
  if (/^ask$/i.test(text)) throw new Error("Type ask followed by your question about this page.");
  return {name: "ask", query: text};
}

function canRead(tab) {
  return Number.isInteger(tab?.id) && /^https?:\/\//i.test(tab.url) &&
    tab.status !== "loading" && !tab.pendingUrl;
}

function updateControls() {
  for (const button of commandButtons) {
    button.disabled = Boolean(task) || (button.dataset.command !== "help" && !canRead(target));
  }
  byId("run").hidden = Boolean(task?.canStop);
  byId("run").disabled = Boolean(task) || !input.value.trim();
  byId("stop").hidden = !task?.canStop;
  byId("prepare").disabled = Boolean(task);
}

function clearPage() {
  const oldTask = task;
  task = null;
  oldTask?.controller.abort();
  target = null;
  transcript.replaceChildren();
  input.value = "";
  byId("model-setup").hidden = true;
  byId("page-title").textContent = "Reading tab…";
  byId("page-site").textContent = "";
  statusLine.textContent = "";
  updateControls();
}

function setPage(tab) {
  const changed = tab?.id !== target?.id || tab?.url !== target?.url;
  if (changed) clearPage();
  target = tab || null;
  let site = "";
  if (/^https?:\/\//i.test(tab?.url)) site = new URL(tab.url).host;
  const title = tab?.title || site || "No webpage selected";
  byId("page-title").textContent = title;
  byId("page-title").title = title;
  byId("page-site").textContent = site !== title ? site : "";
  if (!canRead(tab)) {
    statusLine.textContent = tab?.status === "loading" || tab?.pendingUrl
      ? "Waiting for the page to load…" : "Open a website to use page commands.";
  } else if (changed || statusLine.textContent === "Waiting for the page to load…") {
    statusLine.textContent = "";
  }
  updateControls();
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({active: true, windowId});
  return tab;
}

async function refreshPage() {
  const version = ++refreshVersion;
  try {
    const tab = await activeTab();
    if (version === refreshVersion) setPage(tab);
  } catch {
    if (version === refreshVersion) setPage(null);
  }
}

function showReply(text, message, items = [], error = false, excerpts = false) {
  const turn = document.createElement("section");
  turn.className = error ? "turn error" : "turn";
  const heading = document.createElement("h2");
  heading.dir = "auto";
  heading.textContent = text;
  const body = document.createElement("p");
  body.dir = "auto";
  body.textContent = message;
  turn.append(heading, body);
  if (items.length) {
    const list = document.createElement("ol");
    for (const item of items) {
      const row = document.createElement("li");
      row.dir = "auto";
      row.textContent = item;
      list.append(row);
    }
    if (excerpts) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "Page excerpts";
      details.append(summary, list);
      turn.append(details);
    } else {
      turn.append(list);
    }
  }
  transcript.append(turn);
  if (transcript.childElementCount > 20) transcript.firstElementChild.remove();
  turn.scrollIntoView({block: "start", behavior: "instant"});
  statusLine.textContent = error ? message : "Result added to command results.";
}

function beginTask(canStop, message) {
  task = {controller: new AbortController(), canStop, tab: target};
  statusLine.textContent = message;
  updateControls();
  return task;
}

function endTask(current) {
  if (task !== current) return;
  task = null;
  updateControls();
}

async function stillOnPage(current) {
  if (task !== current) return false;
  const tab = await activeTab();
  if (task !== current) return false;
  if (canRead(tab) && tab.id === current.tab.id && tab.url === current.tab.url) return true;
  clearPage();
  setPage(tab);
  return false;
}

async function runCommand(text) {
  if (!text || task) return;
  let command;
  try {
    command = parseCommand(text);
  } catch (error) {
    showReply(text, error.message, [], true);
    return;
  }
  if (command.name === "help") {
    showReply(text, "Available commands", instructions);
    return;
  }
  if (!canRead(target)) {
    showReply(text, "Open a website and wait for it to finish loading.", [], true);
    return;
  }

  const useModel = command.name === "summarize" || command.name === "ask";
  const current = beginTask(useModel, "Reading the current tab…");
  try {
    if (!await stillOnPage(current)) return;
    const request = {
      type: "assistant.run", command: useModel ? "read" : command.name,
      tabId: current.tab.id, expectedUrl: current.tab.url,
    };
    if (command.name === "find") request.query = command.query;
    const response = await chrome.runtime.sendMessage(request);
    if (!await stillOnPage(current)) return;
    if (!response?.ok) throw new Error(response?.message || "The page command could not be completed.");
    const items = Array.isArray(response.items) ? response.items : [];
    if (useModel) {
      if (!items.length) throw new Error("This page has no readable text for the model.");
      statusLine.textContent = "Working with the on-device model…";
      const question = command.query || "Summarize the main points of this page.";
      const answer = await answerPageQuestion(question, items, current.controller.signal);
      if (!await stillOnPage(current)) return;
      byId("model-setup").hidden = true;
      showReply(text, answer, items, false, true);
    } else {
      showReply(text, response.message || "Done.", items);
    }
  } catch (error) {
    if (task !== current) return;
    if (error.name === "ModelSetupRequired") {
      byId("model-setup").hidden = false;
      if (!input.value.trim()) input.value = text;
    }
    showReply(text, error.message || "The command could not be completed.", [], true);
  } finally {
    endTask(current);
  }
}

byId("prepare").addEventListener("click", async () => {
  if (task || !canRead(target)) return;
  const current = beginTask(true, "Preparing the on-device model…");
  try {
    await preparePageModel(current.controller.signal, (progress) => {
      if (task === current) statusLine.textContent = `Downloading the model… ${Math.round(progress * 100)}%`;
    });
    if (!await stillOnPage(current)) return;
    byId("model-setup").hidden = true;
    statusLine.textContent = "Model ready. Run your question or summary again.";
  } catch (error) {
    if (task === current) statusLine.textContent = error.message || "Model setup could not finish.";
  } finally {
    endTask(current);
  }
});

byId("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  if (task || !input.value.trim()) return;
  const value = input.value.trim();
  input.value = "";
  updateControls();
  void runCommand(value);
});
input.addEventListener("input", updateControls);
for (const button of commandButtons) {
  button.addEventListener("click", () => {
    if (button.dataset.command) {
      void runCommand(button.dataset.command);
    } else {
      input.value = button.id === "find-text" ? "find " : "ask ";
      updateControls();
      input.focus();
    }
  });
}
byId("stop").addEventListener("click", () => {
  const current = task;
  if (!current?.canStop) return;
  endTask(current);
  current.controller.abort();
  statusLine.textContent = "Stopped.";
  input.focus();
});
byId("settings").addEventListener("click", () => {
  chrome.runtime.openOptionsPage().catch(() => { statusLine.textContent = "Settings could not be opened."; });
});

chrome.tabs.onActivated.addListener((info) => {
  if (info.windowId !== windowId) return;
  clearPage();
  void refreshPage();
});
chrome.tabs.onUpdated.addListener((id, change, tab) => {
  if (!tab.active || tab.windowId !== windowId) return;
  if (!change.status && !change.url && !change.title) return;
  ++refreshVersion;
  if (change.status === "loading" || (change.url && change.url !== target?.url)) clearPage();
  setPage(tab);
});
chrome.tabs.onRemoved.addListener((id) => {
  if (id !== target?.id) return;
  clearPage();
  void refreshPage();
});
chrome.tabs.onReplaced.addListener((_added, removed) => {
  if (removed !== target?.id) return;
  clearPage();
  void refreshPage();
});
window.addEventListener("pagehide", () => { task?.controller.abort(); });
updateControls();
chrome.windows.getCurrent().then((current) => {
  windowId = current.id;
  return refreshPage();
}).catch(() => { setPage(null); });
