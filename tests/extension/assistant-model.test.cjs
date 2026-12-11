const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const vm = require("node:vm");

const source = readFileSync(resolve(__dirname, "../../chrome-extension/assistant-model.js"), "utf8");
function panel(model) {
  const context = vm.createContext({ LanguageModel: model });
  vm.runInContext(source, context);
  return context;
}

test("Q&A checks availability without starting downloads", async () => {
  for (const state of ["downloading", "downloadable", "unavailable"]) {
    let started = false;
    const model = { availability: () => state, create: () => { started = true; } };
    await assert.rejects(panel(model).answerPageQuestion("What is new?", ["Article"], new AbortController().signal),
      state === "unavailable" ? /unavailable/ : { name: "ModelSetupRequired" });
    assert.equal(started, false);
  }
  await assert.rejects(panel().answerPageQuestion("Why?", ["Text"], new AbortController().signal), /on-device AI/);
});

test("on-device Q&A uses numbered text sources and releases the session", async () => {
  const signal = new AbortController().signal;
  let destroyed = false;
  const session = {
    prompt(input, options) {
      assert.equal(options.signal, signal);
      assert.deepEqual(JSON.parse(input), { question: "Which day?", excerpts: [{ number: 1, text: "Friday" }] });
      return " Friday [1]. ";
    },
    destroy() { destroyed = true; }
  };
  const result = await panel({
    availability: () => "available",
    create(options) {
      assert.equal(options.signal, signal);
      assert.equal(options.initialPrompts[0].role, "system");
      return session;
    }
  }).answerPageQuestion("Which day?", ["Friday"], signal);
  assert.equal(result, "Friday [1].");
  assert.equal(destroyed, true);
});

test("an aborted answer is discarded even if the model completes", async () => {
  const controller = new AbortController();
  let destroyed = false;
  const model = panel({
    availability: () => "available",
    create: () => ({
      prompt() { controller.abort(); return "An obsolete answer"; },
      destroy() { destroyed = true; }
    })
  });
  await assert.rejects(model.answerPageQuestion("Why?", ["Text"], controller.signal), { name: "AbortError" });
  assert.equal(destroyed, true);
});

test("explicit setup creates the model on click and reports download progress", async () => {
  const signal = new AbortController().signal;
  let progress = 0;
  let destroyed = false;
  const model = panel({
    availability: () => "downloadable",
    create(options) {
      assert.equal(options.signal, signal);
      options.monitor({ addEventListener(name, listener) {
        assert.equal(name, "downloadprogress");
        listener({ loaded: 0.7 });
      } });
      return { destroy() { destroyed = true; } };
    }
  });
  await model.preparePageModel(signal, value => { progress = value; });
  assert.equal(progress, 0.7);
  assert.equal(destroyed, true);
});
