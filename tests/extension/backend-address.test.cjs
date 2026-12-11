const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const extensionDir = path.join(__dirname, "../../chrome-extension");
const source = readFileSync(path.join(extensionDir, "backend-address.js"), "utf8");
const normalize = vm.runInNewContext(source + "\nnormalizeBackendAddress", { URL });

test("empty settings use the existing backend and local addresses are canonical", () => {
  const defaultUrl = "ws://127.0.0.1:8001/extension/ws";
  for (const value of ["", "  ", null, undefined]) assert.equal(normalize(value), defaultUrl);
  assert.equal(normalize(" WS://LOCALHOST:80/extension/ws "), "ws://localhost/extension/ws");
  assert.equal(normalize("wss://127.0.0.1:9000/custom"), "wss://127.0.0.1:9000/custom");
});

test("rejects non-local, malformed, and credential-bearing endpoints without echoing input", () => {
  const invalid = [
    "ws://example.org/ws", "ws://localhost.example.org/ws", "ws://0.0.0.0/ws",
    "ws://[::1]/ws", "ws://127.0.0.2/ws", "http://localhost/ws", "//localhost/ws",
    "ws://localhost:65536/ws", "ws://localhost@other.example/ws", "ws://@localhost/ws",
    "ws://user:sample-secret@localhost/ws", "ws://localhost/ws#sample-secret", "ws://localhost/#",
    "ws://localhost\\etc/ws", "ws://local\nhost/ws", { url: "ws://localhost/ws" },
  ];
  for (const value of invalid) {
    assert.throws(() => normalize(value), (error) => {
      assert.match(error.message, /Use ws:\/\//);
      assert.doesNotMatch(error.message, /sample-secret/);
      return true;
    });
  }
});

test("an invalid settings save does not persist the token or reconnect", async () => {
  const fields = Object.fromEntries(["url", "token", "name", "url-error", "status", "save"].map(id => [id, {
    value: "", setAttribute() {}, removeAttribute() {}, focus() {},
    addEventListener(event, handler) { this[event] = handler; },
  }]));
  const writes = [], messages = [];
  const chrome = {
    runtime: { sendMessage: async message => messages.push(message) },
    storage: {
      local: { get: async () => ({}), set: async value => writes.push(value) },
      session: { get: async () => ({}) }, onChanged: { addListener() {} },
    },
  };
  const context = vm.createContext({ document: { getElementById: id => fields[id] }, chrome, URL, setTimeout() {} });
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(path.join(extensionDir, "options.js"), "utf8"), context);
  await new Promise(resolve => setImmediate(resolve));
  fields.token.value = "test-token";
  fields.url.value = "ws://remote.example/extension/ws";
  await fields.save.click();
  assert.match(fields["url-error"].textContent, /localhost/);
  assert.equal(writes.length, 0);
  assert.equal(messages.length, 0);
  fields.url.value = "ws://LOCALHOST:8001/extension/ws";
  await fields.save.click();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].backendUrl, "ws://localhost:8001/extension/ws");
  assert.equal(writes[0].token, "test-token");
  assert.equal(messages[0].type, "reconnect");
  assert.equal(fields["url-error"].textContent, "");
});
