const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const extension = path.join(__dirname, "../../chrome-extension");
const turn = () => new Promise(resolve => setImmediate(resolve));
const event = () => ({ addListener(fn) { this.fire = fn; } });

function startWorker({ records = {}, beforeCreate, beforeCleanup, storageRead } = {}) {
  const sockets = [], removed = [], liveTabs = new Set([9, 30]);
  let nextTab = 40;
  class Socket {
    constructor() { this.sent = []; sockets.push(this); }
    send(json) { this.sent.push(JSON.parse(json)); }
    close() {}
    message(value) { return this.onmessage({ data: JSON.stringify(value) }); }
  }
  const chrome = {
    action: { setBadgeText() {}, setBadgeBackgroundColor() {}, onClicked: event() },
    alarms: { create() {}, onAlarm: event() },
    runtime: {
      id: "test", getManifest: () => ({ version: "test" }),
      getURL: file => "chrome-extension://test/" + file,
      onMessage: event(), onStartup: event(), onInstalled: event(),
    },
    storage: {
      local: { get: storageRead || (async () => ({ name: "testing", token: "test" })) },
      session: {
        async get() { if (beforeCleanup) await beforeCleanup; return { ...records }; },
        async set(fields) { Object.assign(records, fields); },
        async remove(key) { delete records[key]; },
      },
    },
    tabs: {
      onRemoved: event(),
      async remove(id) {
        removed.push(id);
        if (!liveTabs.delete(id)) throw new Error("tab already closed");
      },
      async get(id) {
        if (!liveTabs.has(id)) throw new Error("tab already closed");
        return { id };
      },
    },
    windows: {
      async create() {
        if (beforeCreate) await beforeCreate;
        const id = nextTab++;
        liveTabs.add(id);
        return { id: 7, tabs: [{ id }] };
      },
      async remove(windowId) {
        if (windowId === 7) liveTabs.clear();
      },
    },
    debugger: {
      onDetach: event(), onEvent: event(), attach: async () => {}, detach: async () => {},
      async sendCommand(_target, method) {
        if (method === "Page.getFrameTree") return { frameTree: { frame: { id: "main" } } };
        if (method === "Page.createIsolatedWorld") return { executionContextId: 1 };
        return {};
      },
    },
  };
  const ctx = vm.createContext({
    URL, chrome, navigator: { userAgent: "test" }, WebSocket: Socket,
    fetch: async () => ({ status: 200 }),
    setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout,
    setInterval() {}, clearInterval() {},
  });
  ctx.importScripts = (...files) => {
    for (const file of files) vm.runInContext(readFileSync(path.join(extension, file), "utf8"), ctx);
  };
  ctx.importScripts("background.js");
  return { sockets, records, liveTabs, removed, chrome };
}

test("restart removes only recorded worker tab IDs and ignores legacy window IDs", async () => {
  let ready;
  const beforeCleanup = new Promise(resolve => { ready = resolve; });
  const state = startWorker({
    beforeCleanup, records: { workerWindows: [7], "workerTab:30": 30, "workerTab:99": 99, "workerTab:80": 9 },
  });
  state.chrome.runtime.onStartup.fire();
  await turn();
  assert.equal(state.sockets.length, 0);
  ready();
  await turn();
  assert.deepEqual(state.removed, [30, 99]);
  assert.ok(state.liveTabs.has(9));
  assert.equal(state.records.workerWindows, undefined);
  assert.equal(state.records["workerTab:99"], undefined);
  assert.equal(state.sockets.length, 1);
});

test("re-pairing closes the old worker tab and ignores late old socket events", async () => {
  const state = startWorker();
  await turn();
  const first = state.sockets[0];
  await first.message({ type: "welcome" });
  await first.message({ id: 1, cmd: "newTab" });
  const oldId = first.sent.at(-1).result.tabId;
  assert.equal(state.records["workerTab:" + oldId], oldId);

  state.chrome.runtime.onMessage.fire(
    { type: "reconnect" }, { id: "test", url: state.chrome.runtime.getURL("options.html") }, () => {},
  );
  await turn();
  const second = state.sockets[1];
  await second.message({ type: "welcome" });
  await second.message({ id: 2, cmd: "newTab" });
  const newId = second.sent.at(-1).result.tabId;
  first.onopen();
  await first.message({ type: "welcome" });
  first.onclose({ code: 1000 });
  assert.deepEqual(state.removed, [oldId]);
  assert.equal(state.records["workerTab:" + oldId], undefined);
  assert.equal(state.records["workerTab:" + newId], newId);
  assert.ok(state.liveTabs.has(9));
  assert.equal(first.sent.length, 1);
  await second.message({ id: 3, cmd: "closeTab", tabId: newId });
  assert.deepEqual(state.removed, [oldId, newId]);
  assert.equal(state.records["workerTab:" + newId], undefined);
});

test("disconnect during window creation cleans up the late-arriving worker tab", async () => {
  let create;
  const beforeCreate = new Promise(resolve => { create = resolve; });
  const state = startWorker({ beforeCreate });
  await turn();
  const socket = state.sockets[0];
  await socket.message({ type: "welcome" });
  const opening = socket.message({ id: 1, cmd: "newTab" });
  socket.onclose({ code: 1006 });
  create();
  await opening;
  assert.deepEqual(state.removed, [40]);
  assert.equal(state.records["workerTab:40"], undefined);
  assert.equal(socket.sent.at(-1).ok, false);
});

test("a slow settings read from before re-pairing cannot authenticate a second socket", async () => {
  let finishRead;
  const stale = new Promise(resolve => { finishRead = resolve; });
  let reads = 0;
  const state = startWorker({
    storageRead: () => ++reads === 1 ? stale : Promise.resolve({ name: "new", token: "current" }),
  });
  await turn();
  state.chrome.runtime.onMessage.fire(
    { type: "reconnect" }, { id: "test", url: state.chrome.runtime.getURL("options.html") }, () => {},
  );
  await turn();
  finishRead({ name: "old", token: "expired" });
  await turn();
  assert.equal(state.sockets.length, 1);
  state.sockets[0].onopen();
  assert.equal(state.sockets[0].sent[0].token, "current");
});
