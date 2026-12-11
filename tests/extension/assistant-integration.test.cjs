const assert = require("node:assert/strict");
const http = require("node:http");
const { createRequire } = require("node:module");
const { resolve } = require("node:path");
const { test } = require("node:test");
const { chromium, expect } = createRequire(resolve(__dirname, "../../frontend/package.json"))("@playwright/test");

const extension = resolve(__dirname, "../../chrome-extension");

// From the repository root: node --test tests/extension/assistant-integration.test.cjs
// To use Chrome for Testing in PowerShell, set $env:CHROME_TEST_BINARY to its executable path.
test("installed panel targets the active page, scrolls it, clears old results and opens settings", async t => {
  const server = http.createServer((req, res) => {
    const title = req.url === "/second" ? "Second page" : "Field notes";
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(`<!doctype html><title>${title}</title><main style="min-height:300vh">
      <h1>${title}</h1><h2>Local observations</h2></main>`);
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  let context;
  t.after(async () => {
    try {
      await context?.close();
    } finally {
      await new Promise(resolve => server.close(resolve));
    }
  });
  const origin = "http://127.0.0.1:" + server.address().port;
  context = await chromium.launchPersistentContext("", {
    channel: "chromium",
    executablePath: process.env.CHROME_TEST_BINARY || undefined,
    headless: true,
    reducedMotion: "reduce",
    ignoreDefaultArgs: ["--disable-extensions"],
    args: ["--disable-extensions-except=" + extension, "--load-extension=" + extension],
  });
  const worker = context.serviceWorkers()[0] || await context.waitForEvent("serviceworker", {timeout: 15000});
  assert.equal(new URL(worker.url()).pathname, "/background.js");
  const panelPath = await worker.evaluate(() => chrome.runtime.getManifest().side_panel.default_path);
  const target = await context.newPage();
  const firstUrl = origin + "/first";
  await target.goto(firstUrl);

  // Headless Chrome does not expose the native side panel as a Playwright page.
  // Load its packaged document in a background tab and keep the fixture active.
  const panel = await context.newPage();
  const panelErrors = [];
  panel.on("pageerror", error => panelErrors.push(error.message));
  await panel.goto(new URL(panelPath, worker.url()).href);
  await target.bringToFront();
  await expect(panel.locator("#page-title")).toHaveText("Field notes");
  const selectCommand = name => panel.getByRole("button", {name, exact: true}).evaluate(button => button.click());
  const transcript = panel.getByRole("region", {name: "Command results"});
  await selectCommand("Outline");
  await expect(transcript.getByRole("listitem")).toHaveText(["H1 · Field notes", "H2 · Local observations"]);
  await selectCommand("Read text");
  await expect(transcript.locator("section").last().getByRole("listitem")).toHaveText(["Field notes", "Local observations"]);
  await selectCommand("Scroll down");
  await expect(transcript).toContainText("Scrolled down.");
  await expect.poll(() => target.evaluate(() => scrollY)).toBeGreaterThan(0);
  await selectCommand("Scroll up");
  await expect.poll(() => target.evaluate(() => scrollY)).toBe(0);

  const tabId = await worker.evaluate(async () => (await chrome.tabs.query({active: true, lastFocusedWindow: true}))[0].id);
  const staleScroll = expectedUrl => panel.evaluate(request => chrome.runtime.sendMessage(request), {
    type: "assistant.run", command: "scrollDown", tabId, expectedUrl,
  });
  await target.goto(origin + "/second");
  await expect(panel.locator("#page-title")).toHaveText("Second page");
  await expect(transcript).toBeEmpty();
  const staleUrl = await staleScroll(firstUrl);
  assert.equal(staleUrl.ok, false);
  assert.match(staleUrl.message, /page changed/i);
  const otherTab = await context.newPage();
  await otherTab.goto(target.url());
  await otherTab.bringToFront();
  const staleTab = await staleScroll(target.url());
  assert.equal(staleTab.ok, false);
  assert.match(staleTab.message, /page changed/i);
  assert.equal(await otherTab.evaluate(() => scrollY), 0);
  assert.equal(await target.evaluate(() => scrollY), 0);

  const opened = context.waitForEvent("page");
  await selectCommand("Settings");
  const options = await opened;
  await options.waitForURL(new URL("options.html", worker.url()).href);
  await expect(options.getByLabel("Pairing token")).toBeVisible();
  assert.deepEqual(panelErrors, []);
});
