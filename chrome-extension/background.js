// Brand-Intel Browser Link -- background service worker.
//
// WHAT IT DOES. Keeps one WebSocket to the Brand Intelligence backend on this
// computer and carries out its commands in THIS Chrome: open a tab, load a
// page, report the page's own network responses, run a small read-only
// script, move the mouse, type. The backend's existing engines decide what
// to do; this file only does it. It never sends anything anywhere except to
// that local backend.
//
// HOW IT STAYS QUIET.
//   * Every tab is opened in its own small window, so it is the visible tab
//     of that window and Chrome does not throttle it as a background tab.
//   * Page data is read from the site's OWN responses (Network domain), so
//     this extension makes no requests of its own to the sites.
//   * Scripts run in an ISOLATED world (Page.createIsolatedWorld): they see
//     the DOM; the page's scripts cannot see them. Runtime.enable -- the
//     classic automation tell -- is never called.
//   * Mouse and keys go through Input.dispatch*Event: real, trusted events.

const DEFAULT_BACKEND = "ws://127.0.0.1:8001/extension/ws";
const VERSION = chrome.runtime.getManifest().version;
// Response types the backend's engines read. Images, scripts, fonts and
// media are never forwarded (the engines never look at them).
const FORWARD_TYPES = new Set(["Document", "XHR", "Fetch", "Other"]);
const MAX_POST_DATA = 20000;
const PING_MS = 20000; // keeps the service worker alive while connected
const ATTACH_TIMEOUT_MS = 10000;

function withTimeout(promise, ms, message) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(message)), ms); }),
  ]).finally(() => clearTimeout(timer));
}

let ws = null;          // the authenticated socket, once "welcome" arrives
let pending = null;     // a socket still saying hello
let probing = false;    // checking the backend is up before opening a socket
let retryMs = 2000;
let retryTimer = null;
let pingTimer = null;

// tabId -> per-tab state
const tabs = new Map();

// HEADER REWRITES, by owner (the platform whose session asked for them).
// Each rule: { parts: [url substrings], set: {header: value}, dropPrefixes: [..] }.
// Used for ONE thing today: Instagram's deep account search answers only an
// app User-Agent, so that one request -- and nothing else -- is sent with
// one, exactly as the main tool's launched browser does. Only the worker
// tabs this extension opened are paused (Fetch is a debugger domain); the
// analyst's own tabs are never touched.
const headerRules = new Map();

// ------------------------------------------------------------------ status

async function setStatus(state, detail) {
  const text = { on: "ON", refused: "KEY", off: "OFF" }[state] || "OFF";
  const color = state === "on" ? "#1a7f37" : (state === "refused" ? "#b54708" : "#b42318");
  try {
    await chrome.action.setBadgeText({ text });
    await chrome.action.setBadgeBackgroundColor({ color });
    await chrome.storage.session.set({ status: { state, detail: detail || "", at: Date.now() } });
  } catch (e) { /* badge is cosmetic */ }
}

async function readSettings() {
  let { backendUrl, token, name } = await chrome.storage.local.get(["backendUrl", "token", "name"]);
  // A NAME PER CHROME PROFILE. Several profiles can connect at once, one
  // worker each; a profile that was never given a name gets a random one
  // once, so two of them can never collide and replace each other.
  if (!(name || "").trim()) {
    name = "Chrome-" + Math.random().toString(36).slice(2, 6);
    await chrome.storage.local.set({ name });
  }
  return { url: (backendUrl || DEFAULT_BACKEND).trim(), token: (token || "").trim(), name: name.trim() };
}

// -------------------------------------------------------------- connection

// Is the backend listening? Asked with a plain HTTP request first because a
// WebSocket to a closed port makes Chrome log "WebSocket connection ...
// failed" on chrome://extensions as an ERROR every few seconds while the
// backend is stopped -- noise that hid real problems. A refused fetch() is
// caught here and logs nothing there.
async function backendUp(wsUrl) {
  let statusUrl;
  try {
    const u = new URL(wsUrl);
    u.protocol = u.protocol === "wss:" ? "https:" : "http:";
    u.pathname = u.pathname.replace(/\/ws\/?$/, "/status");
    u.search = "";
    statusUrl = u.toString();
  } catch (e) {
    return true; // unusual address: let the WebSocket report what is wrong
  }
  try {
    const r = await fetch(statusUrl, { cache: "no-store" });
    return r.status > 0;
  } catch (e) {
    return false;
  }
}

function retryLater() {
  clearTimeout(retryTimer);
  retryTimer = setTimeout(connect, retryMs);
  retryMs = Math.min(retryMs * 2, 60000);
}

async function connect() {
  if (ws || pending || probing) return;
  clearTimeout(retryTimer);
  const { url, token, name } = await readSettings();
  if (!token) {
    await setStatus("refused", "No pairing token yet. Open this extension's options and paste it.");
    return;
  }
  probing = true;
  let up = false;
  try { up = await backendUp(url); } finally { probing = false; }
  if (ws || pending) return; // another call connected meanwhile
  if (!up) {
    await setStatus("off", "Backend not reachable. Is it running?");
    retryLater();
    return;
  }
  let sock;
  try {
    sock = new WebSocket(url);
  } catch (e) {
    await setStatus("off", `Bad backend address: ${e.message || e}`);
    return;
  }
  pending = sock;
  sock.onopen = () => {
    sock.send(JSON.stringify({ type: "hello", token, name, version: VERSION, userAgent: navigator.userAgent }));
  };
  sock.onmessage = (ev) => onMessage(sock, ev.data);
  sock.onerror = () => {};
  sock.onclose = (ev) => {
    if (pending === sock) pending = null;
    const wasLive = ws === sock;
    if (wasLive) {
      ws = null;
      clearInterval(pingTimer);
      closeAllTabs("the backend disconnected");
    }
    if (ev.code === 4401) {
      setStatus("refused", "The backend refused the pairing token. Paste the current one in the options.");
      return; // the minute alarm retries; hammering with a wrong key helps nobody
    }
    setStatus("off", wasLive ? `Backend disconnected (code ${ev.code}).` : "Backend not reachable. Is it running?");
    retryLater();
  };
}

function reconnect() {
  for (const s of [ws, pending]) { try { s && s.close(); } catch (e) { /* closing anyway */ } }
  ws = pending = null;
  retryMs = 2000;
  connect();
}

function send(sock, obj) {
  try { sock.send(JSON.stringify(obj)); } catch (e) { /* socket closing; onclose handles it */ }
}

function emit(obj) {
  if (ws) send(ws, obj);
}

async function onMessage(sock, raw) {
  let msg;
  try { msg = JSON.parse(raw); } catch (e) { return; }
  if (msg.type === "welcome") {
    if (pending === sock) pending = null;
    ws = sock;
    retryMs = 2000;
    clearInterval(pingTimer);
    pingTimer = setInterval(() => emit({ event: "ping" }), PING_MS);
    await setStatus("on", `Connected as "${msg.name || "?"}". Platforms using this Chrome: ${(msg.platforms || []).join(", ") || "none"}.`);
    return;
  }
  if (msg.type === "refused") {
    await setStatus("refused", msg.reason || "refused");
    return;
  }
  if (sock !== ws || msg.id === undefined || !msg.cmd) return; // only the authenticated socket may command
  try {
    const result = await handle(msg);
    send(sock, { id: msg.id, ok: true, result: result === undefined ? null : result });
  } catch (e) {
    send(sock, { id: msg.id, ok: false, error: String((e && e.message) || e) });
  }
}

// ------------------------------------------------------------- tab helpers

function cdp(tabId, method, params) {
  return chrome.debugger.sendCommand({ tabId }, method, params || {});
}

function tabState(tabId) {
  const t = tabs.get(tabId);
  if (!t) throw new Error(`tab ${tabId} is not one of ours (closed?)`);
  return t;
}

async function rememberWindows() {
  const ids = [...tabs.values()].map((t) => t.windowId);
  try { await chrome.storage.session.set({ workerWindows: ids }); } catch (e) { /* best effort */ }
}

async function closeTab(tabId, reason) {
  const t = tabs.get(tabId);
  if (!t) return;
  tabs.delete(tabId);
  finishNav(t, null, new Error(reason || "tab closed"));
  try { await chrome.debugger.detach({ tabId }); } catch (e) { /* already detached */ }
  try { await chrome.windows.remove(t.windowId); } catch (e) { /* already gone */ }
  await rememberWindows();
}

function closeAllTabs(reason) {
  for (const tabId of [...tabs.keys()]) closeTab(tabId, reason);
}

async function newTab() {
  const win = await chrome.windows.create({
    url: "about:blank", focused: false, type: "normal", width: 1280, height: 900,
  });
  const tabId = win.tabs[0].id;
  const t = {
    tabId, windowId: win.id, mainFrameId: null, worldId: null, url: "about:blank",
    requests: new Map(), nav: null,
  };
  tabs.set(tabId, t);
  await rememberWindows();
  try {
    await withTimeout(chrome.debugger.attach({ tabId }, "1.3"), ATTACH_TIMEOUT_MS,
      "Chrome did not hand over the tab in time (DevTools open on it, or the page crashed)");
    await cdp(tabId, "Page.enable");
    // Know at once when the page's renderer dies ("Aw, Snap!"), instead of
    // waiting out a timeout. Inspector events need no enable call.
    await cdp(tabId, "Network.enable", { maxTotalBufferSize: 100000000, maxResourceBufferSize: 25000000 });
    // The worker window is usually not focused; without this the page would
    // see document.hasFocus() === false the whole time.
    await cdp(tabId, "Emulation.setFocusEmulationEnabled", { enabled: true });
    const tree = await cdp(tabId, "Page.getFrameTree");
    t.mainFrameId = tree.frameTree.frame.id;
    await applyFetch(t);
  } catch (e) {
    await closeTab(tabId, "could not attach");
    throw new Error(`could not take control of the new tab: ${e.message || e}`);
  }
  const vp = await evaluate(t, "({width: innerWidth, height: innerHeight})").catch(() => null);
  return { tabId, viewport: vp ? vp.value : null };
}

// ---------------------------------------------------------- header rewrite

function allRules() {
  return [...headerRules.values()].flat();
}

// Pause only the URLs a rule names; nothing else is held up.
async function applyFetch(t) {
  const rules = allRules();
  if (!rules.length) {
    if (t.fetchOn) { await cdp(t.tabId, "Fetch.disable").catch(() => {}); t.fetchOn = false; }
    return;
  }
  const patterns = [];
  for (const r of rules) for (const p of r.parts) patterns.push({ urlPattern: `*${p}*`, requestStage: "Request" });
  await cdp(t.tabId, "Fetch.enable", { patterns });
  t.fetchOn = true;
}

async function setHeaderRules(owner, rules) {
  if (rules && rules.length) headerRules.set(owner, rules);
  else headerRules.delete(owner);
  for (const t of tabs.values()) {
    try { await applyFetch(t); } catch (e) { /* tab going away */ }
  }
  return { rules: allRules().length };
}

function rewrittenHeaders(url, headers) {
  const rule = allRules().find((r) => r.parts.some((p) => url.includes(p)));
  if (!rule) return null;
  const out = [];
  const setLower = new Set(Object.keys(rule.set || {}).map((k) => k.toLowerCase()));
  for (const [name, value] of Object.entries(headers || {})) {
    const low = name.toLowerCase();
    if (setLower.has(low)) continue;
    if ((rule.dropPrefixes || []).some((pre) => low.startsWith(pre))) continue;
    out.push({ name, value: String(value) });
  }
  for (const [name, value] of Object.entries(rule.set || {})) out.push({ name, value: String(value) });
  return out;
}

async function onRequestPaused(tabId, params) {
  const headers = rewrittenHeaders(params.request.url, params.request.headers);
  try {
    if (headers) await cdp(tabId, "Fetch.continueRequest", { requestId: params.requestId, headers });
    else await cdp(tabId, "Fetch.continueRequest", { requestId: params.requestId });
  } catch (e) {
    // Never leave a request hanging: let it go unchanged.
    await cdp(tabId, "Fetch.continueRequest", { requestId: params.requestId }).catch(() => {});
  }
}

// -------------------------------------------------------------- navigation

function finishNav(t, extra, err) {
  const nav = t.nav;
  if (!nav || nav.done) return;
  nav.done = true;
  clearTimeout(nav.timer);
  t.nav = null;
  if (err) nav.reject(err);
  else nav.resolve({
    url: t.url || nav.url, status: nav.status, headers: nav.headers, requestId: nav.requestId,
    ...(extra || {}),
  });
}

function goto(t, { url, waitUntil, timeoutMs, referrer }) {
  if (!/^https?:\/\//i.test(url || "")) return Promise.reject(new Error("only http(s) pages can be opened"));
  if (t.nav) finishNav(t, null, new Error("replaced by a newer navigation"));
  return new Promise((resolve, reject) => {
    const nav = {
      url, waitUntil: waitUntil || "load", resolve, reject, done: false,
      committed: false, loaderId: null, status: null, headers: null, requestId: null,
    };
    t.nav = nav;
    nav.timer = setTimeout(() => finishNav(t, { timedOut: true }), Math.max(1000, timeoutMs || 30000));
    const params = referrer ? { url, referrer } : { url };
    cdp(t.tabId, "Page.navigate", params).then((r) => {
      if (nav.done) return;
      if (r.errorText) { finishNav(t, null, new Error(`navigation failed: ${r.errorText}`)); return; }
      nav.loaderId = r.loaderId || null;
      if (!r.loaderId || nav.waitUntil === "commit") finishNav(t, {});
    }, (e) => finishNav(t, null, e));
  });
}

// ------------------------------------------------------------ CDP events

chrome.debugger.onEvent.addListener((source, method, params) => {
  const t = tabs.get(source.tabId);
  if (!t) return;
  switch (method) {
    case "Fetch.requestPaused": {
      onRequestPaused(source.tabId, params);
      return;
    }
    case "Network.requestWillBeSent": {
      if (!FORWARD_TYPES.has(params.type)) return;
      const pd = params.request.postData;
      t.requests.set(params.requestId, {
        method: params.request.method,
        postData: typeof pd === "string" ? pd.slice(0, MAX_POST_DATA) : null,
      });
      return;
    }
    case "Network.responseReceived": {
      if (!FORWARD_TYPES.has(params.type)) return;
      const r = t.requests.get(params.requestId) || {};
      Object.assign(r, {
        url: params.response.url, status: params.response.status,
        headers: params.response.headers, type: params.type,
        mainFrame: params.type === "Document" && params.frameId === t.mainFrameId,
      });
      t.requests.set(params.requestId, r);
      const nav = t.nav;
      if (nav && params.type === "Document" && params.frameId === t.mainFrameId
          && (!nav.loaderId || params.loaderId === nav.loaderId)) {
        nav.status = params.response.status;
        nav.headers = params.response.headers;
        nav.requestId = params.requestId;
      }
      return;
    }
    case "Network.loadingFinished": {
      const r = t.requests.get(params.requestId);
      t.requests.delete(params.requestId);
      if (!r || r.status === undefined) return;
      emit({
        event: "response", tabId: t.tabId, requestId: params.requestId, url: r.url,
        status: r.status, headers: r.headers, resourceType: r.type, method: r.method || "GET",
        postData: r.postData, mainFrame: !!r.mainFrame,
      });
      return;
    }
    case "Network.loadingFailed": {
      const r = t.requests.get(params.requestId);
      t.requests.delete(params.requestId);
      // A response that ARRIVED and then failed (an HTTP error with an empty
      // body, which Chrome turns into a failed load) still says what the site
      // answered: forward its status, with no body, so a refusal is told
      // apart from a dead network.
      if (r && r.status !== undefined && !params.canceled) {
        emit({
          event: "response", tabId: t.tabId, requestId: params.requestId, url: r.url,
          status: r.status, headers: r.headers, resourceType: r.type, method: r.method || "GET",
          postData: r.postData, mainFrame: !!r.mainFrame, failed: true,
        });
      }
      const nav = t.nav;
      if (nav && nav.requestId === params.requestId && !params.canceled) {
        finishNav(t, null, new Error(`page failed to load: ${params.errorText}`));
      }
      return;
    }
    case "Page.frameNavigated": {
      if (params.frame.parentId) return;
      t.mainFrameId = params.frame.id;
      t.url = params.frame.url;
      t.worldId = null; // the old document's isolated world is gone
      if (t.nav) t.nav.committed = true;
      emit({ event: "url", tabId: t.tabId, url: t.url });
      return;
    }
    case "Page.navigatedWithinDocument": {
      if (params.frameId !== t.mainFrameId) return;
      t.url = params.url;
      emit({ event: "url", tabId: t.tabId, url: t.url });
      return;
    }
    case "Page.domContentEventFired": {
      if (t.nav && t.nav.committed && t.nav.waitUntil === "domcontentloaded") finishNav(t, {});
      return;
    }
    case "Page.loadEventFired": {
      if (t.nav && t.nav.committed) finishNav(t, {});
      return;
    }
    case "Page.javascriptDialogOpening": {
      // Leaving a page ("Leave site?") is allowed; anything else is dismissed,
      // as a person clicks it away. Reported, so the backend knows it happened.
      const accept = params.type === "beforeunload" || params.type === "alert";
      cdp(source.tabId, "Page.handleJavaScriptDialog", { accept }).catch(() => {});
      emit({ event: "dialog", tabId: t.tabId, kind: params.type, message: String(params.message || "").slice(0, 300) });
      return;
    }
    case "Inspector.targetCrashed": {
      finishNav(t, null, new Error("the page crashed in Chrome (\"Aw, Snap!\")"));
      emit({ event: "closed", tabId: t.tabId, reason: "the page crashed in Chrome" });
      closeTab(t.tabId, "the page crashed");
      return;
    }
    default:
  }
});

chrome.debugger.onDetach.addListener((source, reason) => {
  const t = tabs.get(source.tabId);
  if (!t) return;
  const why = reason === "canceled_by_user"
    ? "you pressed Cancel on Chrome's debugging bar"
    : `Chrome detached the tab (${reason})`;
  emit({ event: "closed", tabId: source.tabId, reason: why });
  closeTab(source.tabId, why);
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (!tabs.has(tabId)) return;
  emit({ event: "closed", tabId, reason: "the tab was closed" });
  closeTab(tabId, "the tab was closed");
});

// ------------------------------------------------------------------ scripts

async function ensureWorld(t) {
  if (t.worldId) return t.worldId;
  if (!t.mainFrameId) {
    const tree = await cdp(t.tabId, "Page.getFrameTree");
    t.mainFrameId = tree.frameTree.frame.id;
  }
  const w = await cdp(t.tabId, "Page.createIsolatedWorld", { frameId: t.mainFrameId, worldName: "bi" });
  t.worldId = w.executionContextId;
  return t.worldId;
}

async function evaluate(t, expression) {
  for (let attempt = 0; attempt < 2; attempt++) {
    let r;
    try {
      const contextId = await ensureWorld(t);
      r = await cdp(t.tabId, "Runtime.evaluate", {
        expression, contextId, awaitPromise: true, returnByValue: true,
      });
    } catch (e) {
      // The document changed under us (a navigation): make a fresh world once.
      if (attempt === 0 && /context|frame/i.test(String(e.message || e))) { t.worldId = null; t.mainFrameId = null; continue; }
      throw e;
    }
    if (r.exceptionDetails) {
      const d = r.exceptionDetails;
      const text = (d.exception && (d.exception.description || d.exception.value)) || d.text || "script error";
      throw new Error(String(text).split("\n")[0]);
    }
    return { value: r.result ? r.result.value : undefined };
  }
  throw new Error("page script context was not available");
}

// ------------------------------------------------------------------- input

const KEYS = {
  Enter: { code: "Enter", keyCode: 13, text: "\r" },
  Tab: { code: "Tab", keyCode: 9 },
  Backspace: { code: "Backspace", keyCode: 8 },
  Delete: { code: "Delete", keyCode: 46 },
  Escape: { code: "Escape", keyCode: 27 },
  ArrowDown: { code: "ArrowDown", keyCode: 40 },
  ArrowUp: { code: "ArrowUp", keyCode: 38 },
  ArrowLeft: { code: "ArrowLeft", keyCode: 37 },
  ArrowRight: { code: "ArrowRight", keyCode: 39 },
};

function charKey(ch) {
  const up = ch.toUpperCase();
  if (/^[A-Z]$/.test(up)) return { code: `Key${up}`, keyCode: up.charCodeAt(0) };
  if (/^[0-9]$/.test(ch)) return { code: `Digit${ch}`, keyCode: ch.charCodeAt(0) };
  if (ch === " ") return { code: "Space", keyCode: 32 };
  return { code: "", keyCode: 0 };
}

async function pressKey(tabId, { key, text }) {
  if (text !== undefined && text !== null) {
    const k = charKey(text);
    await cdp(tabId, "Input.dispatchKeyEvent", {
      type: "keyDown", key: text, code: k.code, text, unmodifiedText: text,
      windowsVirtualKeyCode: k.keyCode,
    });
    await cdp(tabId, "Input.dispatchKeyEvent", {
      type: "keyUp", key: text, code: k.code, windowsVirtualKeyCode: k.keyCode,
    });
    return;
  }
  // A shortcut such as "Control+A": modifiers held, then the key, with the
  // editing command Chrome would run for it (so select-all really selects).
  if (/\+/.test(key) && key.length > 1) {
    const parts = key.split("+");
    const main = parts.pop();
    const bits = { Alt: 1, Control: 2, Meta: 4, Shift: 8 };
    const modifiers = parts.reduce((m, p) => m | (bits[p] || 0), 0);
    const ck = KEYS[main] || charKey(main.length === 1 ? main.toLowerCase() : main);
    const lower = main.length === 1 ? main.toLowerCase() : main;
    const commands = (modifiers & 2 || modifiers & 4) && lower === "a" ? ["selectAll"] : [];
    await cdp(tabId, "Input.dispatchKeyEvent", {
      type: "rawKeyDown", key: lower, code: ck.code, windowsVirtualKeyCode: ck.keyCode, modifiers, commands,
    });
    await cdp(tabId, "Input.dispatchKeyEvent", {
      type: "keyUp", key: lower, code: ck.code, windowsVirtualKeyCode: ck.keyCode, modifiers,
    });
    return;
  }
  const k = KEYS[key];
  if (!k) throw new Error(`unsupported key ${key}`);
  await cdp(tabId, "Input.dispatchKeyEvent", {
    type: "keyDown", key, code: k.code, windowsVirtualKeyCode: k.keyCode,
    ...(k.text ? { text: k.text, unmodifiedText: k.text } : {}),
  });
  await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", key, code: k.code, windowsVirtualKeyCode: k.keyCode });
}

// ----------------------------------------------------------------- cookies

const HASHED_IDS = new Set(["ds_user_id"]);

async function sha256(text) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function cookiesFor(domains) {
  const seen = new Set();
  const out = [];
  for (const domain of domains || []) {
    for (const c of await chrome.cookies.getAll({ domain })) {
      const id = `${c.domain}|${c.path}|${c.name}`;
      if (seen.has(id)) continue;
      seen.add(id);
      // VALUES ARE MASKED: the backend only needs to know a login cookie is
      // there; the real session tokens never leave this Chrome. The one
      // exception is a HASH of Instagram's account id (ds_user_id, not a
      // secret): the backend picks this account's app identity from it, so
      // the same account always presents as the same phone.
      let value = c.value ? "set" : "";
      if (c.value && HASHED_IDS.has(c.name)) value = "h:" + (await sha256(c.value));
      out.push({
        name: c.name, value, domain: c.domain, path: c.path,
        expires: c.expirationDate || -1, httpOnly: c.httpOnly, secure: c.secure,
        sameSite: { no_restriction: "None", lax: "Lax", strict: "Strict" }[c.sameSite] || "Lax",
      });
    }
  }
  return { cookies: out };
}

// ---------------------------------------------------------------- commands

async function handle(msg) {
  switch (msg.cmd) {
    case "newTab":
      return newTab();
    case "closeTab":
      await closeTab(msg.tabId, "closed by the backend");
      return {};
    case "goto":
      return goto(tabState(msg.tabId), msg);
    case "evaluate":
      return evaluate(tabState(msg.tabId), msg.expression);
    case "getBody":
      tabState(msg.tabId);
      return cdp(msg.tabId, "Network.getResponseBody", { requestId: msg.requestId });
    case "mouse": {
      const t = tabState(msg.tabId);
      const p = { type: msg.type, x: msg.x || 0, y: msg.y || 0, pointerType: "mouse" };
      const BIT = { left: 1, right: 2, middle: 4 };
      if (msg.type === "mousePressed") {
        t.buttons = (t.buttons || 0) | (BIT[msg.button || "left"] || 1);
        Object.assign(p, { button: msg.button || "left", clickCount: msg.clickCount || 1, buttons: t.buttons, force: 0.5 });
      } else if (msg.type === "mouseReleased") {
        t.buttons = (t.buttons || 0) & ~(BIT[msg.button || "left"] || 1);
        Object.assign(p, { button: msg.button || "left", clickCount: msg.clickCount || 1, buttons: t.buttons, force: 0 });
      } else if (msg.type === "mouseWheel") {
        Object.assign(p, { deltaX: msg.deltaX || 0, deltaY: msg.deltaY || 0, buttons: t.buttons || 0 });
      } else {
        Object.assign(p, { button: t.buttons ? "left" : "none", buttons: t.buttons || 0, force: t.buttons ? 0.5 : 0 });
      }
      await cdp(msg.tabId, "Input.dispatchMouseEvent", p);
      return {};
    }
    case "key":
      tabState(msg.tabId);
      await pressKey(msg.tabId, msg);
      return {};
    case "screenshot": {
      tabState(msg.tabId);
      const params = { format: msg.format || "png" };
      if (msg.fullPage) {
        const m = await cdp(msg.tabId, "Page.getLayoutMetrics");
        const s = m.cssContentSize || m.contentSize;
        Object.assign(params, { captureBeyondViewport: true, clip: { x: 0, y: 0, width: s.width, height: s.height, scale: 1 } });
      }
      return cdp(msg.tabId, "Page.captureScreenshot", params);
    }
    case "focus": {
      const t = tabState(msg.tabId);
      await chrome.windows.update(t.windowId, { focused: true });
      return {};
    }
    case "cookies":
      return cookiesFor(msg.domains);
    case "rewriteHeaders":
      return setHeaderRules(String(msg.owner || ""), msg.rules || []);
    default:
      throw new Error(`unknown command ${msg.cmd}`);
  }
}

// ----------------------------------------------------------------- startup

async function cleanupStaleWindows() {
  // A service worker restart forgets its tabs; close the windows it left.
  try {
    const { workerWindows } = await chrome.storage.session.get("workerWindows");
    for (const id of workerWindows || []) {
      try { await chrome.windows.remove(id); } catch (e) { /* already closed */ }
    }
    await chrome.storage.session.set({ workerWindows: [] });
  } catch (e) { /* best effort */ }
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg && msg.type === "reconnect") { reconnect(); reply({ ok: true }); }
  return false;
});

chrome.action.onClicked.addListener(() => chrome.runtime.openOptionsPage());

chrome.alarms.create("bi-reconnect", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "bi-reconnect") connect(); });
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);

cleanupStaleWindows().then(connect);
