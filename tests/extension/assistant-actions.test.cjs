const { after, before, test } = require("node:test");
const assert = require("node:assert/strict");
const { createRequire } = require("node:module");
const { resolve } = require("node:path");
const { existsSync } = require("node:fs");
const { chromium } = createRequire(resolve(__dirname, "../../frontend/package.json"))("@playwright/test");

const actionScript = resolve(__dirname, "../../chrome-extension/assistant-actions.js");
let browser;
before(async () => {
  const channel = process.env.CHROME_CHANNEL || (existsSync(chromium.executablePath()) ? undefined : "chrome");
  browser = await chromium.launch({ channel });
});
after(async () => { await browser?.close(); });

async function fixture(t, html) {
  const page = await browser.newPage({ reducedMotion: "reduce", viewport: { width: 800, height: 600 } });
  t.after(() => page.close());
  await page.setContent(html);
  await page.addScriptTag({ path: actionScript });
  const run = (...args) => page.evaluate(args => runAssistantPageAction(...args), args);
  return { page, run };
}

test("outline, named links and main text omit hidden and editable descendants", async t => {
  const { run } = await fixture(t, `
    <header><h1>Library</h1><article>Sidebar promotion</article></header>
    <main><h2>Research <em>notes</em><span hidden>Hidden</span></h2>
      <p>Visible <span contenteditable>Unsent draft</span>text.<br>Second line.</p>
      <p data-private>Private section</p>
      <span style="position:absolute;clip:rect(0,0,0,0)">Screen reader duplicate</span>
      <a href="/private?token=sensitive"><img alt="Public catalogue" width="20" height="20"></a>
      <a href="/login" aria-label="Account"><span aria-hidden="true">★</span></a>
      <a href="/docs">Docs <span style="opacity:0">secret</span></a>
      <details><summary>Summary</summary>Closed content</details>
      <section style="display:none"><h2>Hidden heading</h2></section>
      <form><a href="/secret">Preview</a><textarea>Private field</textarea></form>
    </main>`);
  assert.deepEqual((await run("outline")).items, ["H1 · Library", "H2 · Research notes"]);
  assert.deepEqual((await run("links")).items, ["Public catalogue", "Account", "Docs"]);
  const excerpt = (await run("read")).items.join(" ");
  assert.match(excerpt, /Research notes/);
  assert.match(excerpt, /Visible text\. Second line/);
  assert.match(excerpt, /Summary/);
  assert.doesNotMatch(excerpt, /Closed|secret|sensitive|draft|Library|Private|Preview|Hidden|promotion|duplicate/i);
});

test("find matches literal punctuation across inline markup and scrolls to the occurrence", async t => {
  const { run, page } = await fixture(t, `
    <p>Release 201</p><p style="height:1200px">Earlier text</p>
    <p>Release <strong>2.1</strong> is ready</p><div style="height:850px"></div>
    <p>Split<span contenteditable>secret</span>word</p>`);
  assert.equal((await run("find", "RELEASE 2.1")).ok, true);
  assert.equal(await page.evaluate(() => getSelection().toString()), "Release 2.1");
  assert.ok(await page.evaluate(() => scrollY > 650));
  assert.equal((await run("find", "Splitword")).ok, false);
  assert.equal((await run("find", "secret")).ok, false);
  assert.equal((await run("find", ".*")).ok, false);
  for (const query of ["  ", null, "x".repeat(241)]) {
    assert.equal((await run("find", query)).ok, false);
  }
});

test("scroll chooses the nested reading pane and honors reduced motion and boundaries", async t => {
  const { run, page } = await fixture(t, `
    <style>* { margin:0 } main { height:100vh; overflow-y:auto; scroll-behavior:smooth }</style>
    <main><p style="height:1200px">Text</p></main>`);
  const position = () => page.locator("main").evaluate(el => el.scrollTop);
  assert.match((await run("scrollUp")).message, /top/);
  await run("scrollDown");
  assert.equal(await position(), 540);
  assert.equal(await page.evaluate(() => scrollY), 0);
  await run("scrollDown");
  assert.equal(await position(), 600);
  assert.match((await run("scrollDown")).message, /bottom/);
  await run("scrollUp");
  assert.equal(await position(), 60);
});

test("ordinary pages use native smooth scrolling by default", async t => {
  const { run, page } = await fixture(t, "<!doctype html><p style='height:2000px'>Reading</p>");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.evaluate(() => {
    const nativeScroll = Element.prototype.scrollBy;
    Element.prototype.scrollBy = function (options) {
      document.body.dataset.behavior = options.behavior;
      return nativeScroll.call(this, options);
    };
  });
  assert.equal((await run("scrollDown")).ok, true);
  assert.equal(await page.locator("body").getAttribute("data-behavior"), "smooth");
  await page.waitForFunction(() => scrollY === 540);
});

test("page changes get rejected before scrolling and long output stays bounded", async t => {
  const { run, page } = await fixture(t, "<main>" + "<h2>Test heading</h2>".repeat(100)
    + "<p>" + "text ".repeat(4000) + "</p></main>");
  assert.equal((await run("scrollDown", "", "https://different.example")).ok, false);
  assert.equal(await page.evaluate(() => scrollY), 0);
  assert.equal((await run("outline")).items.length, 30);
  const excerpt = (await run("read")).items;
  assert.ok(excerpt.length <= 60 && excerpt.join("").length <= 5500);
  await page.locator("h2").evaluateAll(headings => headings.forEach(heading => heading.remove()));
  assert.equal((await run("read")).items.join("").length, 5500);
  assert.equal((await run("unsupported")).ok, false);
});

test("focused sign-in and verification controls hand off before reading or scrolling", async t => {
  const { run, page } = await fixture(t, `
    <main><h1>Article</h1><a href="#login">Sign in</a>
      <form><input type="password"><input autocomplete="section-login one-time-code"></form>
      <iframe title="Security challenge" srcdoc="<button>Continue</button>"></iframe>
      <div style="height:2000px"></div></main>`);
  assert.equal((await run("read")).ok, true);
  for (const selector of ["[type=password]", "[autocomplete]", "iframe"]) {
    await page.locator(selector).focus();
    for (const command of ["read", "scrollDown"]) {
      const result = await run(command);
      assert.equal(result.ok, false, selector);
      assert.match(result.message, /finish the sign-in or verification step/i);
    }
    assert.equal(await page.evaluate(() => scrollY), 0);
  }
  await page.locator("a").focus();
  assert.deepEqual((await run("outline")).items, ["H1 · Article"]);
});

test("unseen credential fields and ordinary embedded content allow normal reading", async t => {
  const { run, page } = await fixture(t, `
    <h1>Public report</h1><input type="password" style="opacity:0">
    <iframe title="Quarterly chart" srcdoc="Sales"></iframe>`);
  for (const selector of ["input", "iframe"]) {
    await page.locator(selector).focus();
    assert.deepEqual((await run("outline")).items, ["H1 · Public report"]);
  }
});
