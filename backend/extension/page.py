"""Playwright-shaped objects backed by a real tab in the analyst's Chrome.

Only the slice of Playwright's API the engines actually call is here:

    ctx.new_page() / ctx.cookies() / ctx.close()
    page.goto / url / on("response") / evaluate / wait_for_function /
         inner_text / query_selector / content / title / screenshot /
         wait_for_timeout / is_closed / close / mouse / keyboard
    response.url / status / ok / headers / request / text() / json()

Anything else raises AttributeError -- loudly -- rather than quietly doing
nothing, so an engine that needs more fails its first test instead of
returning an empty sweep.

HOW EACH MAPS ONTO THE EXTENSION (chrome-extension/background.js):
  * every tab is its own small Chrome window, so it is the visible tab of
    its window and Chrome does not throttle it like a background tab;
  * goto = Page.navigate (with a Referer when given), waiting for
    DOMContentLoaded / load in that tab;
  * response events = the tab's own Network traffic, sent when a response
    has FINISHED loading; the body is fetched only when an engine asks;
  * evaluate runs in an ISOLATED world: it sees the page's DOM, the page's
    scripts cannot see it (same idea as patchright's isolated worlds);
  * mouse / keyboard = Input.dispatch*Event, i.e. real, trusted input events.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import time
from pathlib import Path
from typing import Any, Callable, Optional

from backend.extension.bridge import Bridge, ExtensionError, ExtensionTimeout, bridge as default_bridge

_NO_ARG = object()

# Which sites' cookies prove a platform's login (registry.required_cookies
# names them). Only these domains are ever asked for.
COOKIE_DOMAINS = {
    "twitter": ["x.com", "twitter.com"],
    "facebook": ["facebook.com"],
    "instagram": ["instagram.com"],
    "threads": ["threads.net", "threads.com"],
    "tiktok": ["tiktok.com"],
}

# goto's wait_until -> the tab event the extension waits for.
_WAIT_UNTIL = {
    "commit": "commit",
    "domcontentloaded": "domcontentloaded",
    "load": "load",
    # Playwright's "networkidle" has no cheap equivalent; load is the
    # closest honest stand-in (engines here never rely on idle).
    "networkidle": "load",
}


def _expression(source: str, arg: Any = _NO_ARG) -> str:
    """Playwright's evaluate rule: a string that is a function is CALLED with
    `arg`; anything else is evaluated as an expression. Wrapped so promises
    are awaited either way."""
    call = "__f()" if arg is _NO_ARG else f"__f({json.dumps(arg)})"
    return (
        "(async () => { const __f = (" + source.strip().rstrip(";") + "\n);"
        " return (typeof __f === 'function') ? await " + call + " : await __f; })()"
    )


# What a request's `frame` is when it is not the page's main frame.
_OTHER_FRAME = object()


class ExtensionRequest:
    """`response.request`, as far as engines read it."""

    def __init__(self, data: dict, page: "Optional[ExtensionPage]" = None) -> None:
        self._is_document = str(data.get("resourceType", "")).lower() == "document"
        # The frame this request belongs to, Playwright-style: compare it to
        # `page.main_frame`. The extension marks top-level documents
        # (`mainFrame`); an older one does not, and a document is then taken
        # as the main frame's -- what nearly every document event is.
        main = data.get("mainFrame")
        is_main = bool(main) if main is not None else self._is_document
        self.frame = page.main_frame if (page is not None and is_main) else _OTHER_FRAME
        self.url: str = data.get("url", "")
        self.method: str = data.get("method", "GET")
        # Playwright spells resource types in lower case ("xhr", "fetch").
        self.resource_type: str = str(data.get("resourceType", "")).lower()
        self.post_data: Optional[str] = data.get("postData")
        # Lower-cased, as Playwright gives them: engines look headers up by
        # their lower-case name (Instagram's search box: x-fb-friendly-name).
        self.headers: dict = {str(k).lower(): v
                              for k, v in (data.get("requestHeaders") or {}).items()}

    def all_headers(self):  # pragma: no cover - parity helper
        return self.headers

    def is_navigation_request(self) -> bool:
        return self._is_document


class ExtensionResponse:
    def __init__(self, page: "ExtensionPage", data: dict) -> None:
        self._page = page
        self._request_id = data.get("requestId")
        self.url: str = data.get("url", "")
        self.status: int = int(data.get("status") or 0)
        self.headers: dict = {str(k).lower(): v for k, v in (data.get("headers") or {}).items()}
        self.request = ExtensionRequest(data, page)
        self._body: Optional[str] = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    async def text(self) -> str:
        if self._body is None:
            if not self._request_id:
                raise ExtensionError(f"no response body available for {self.url}")
            res = await self._page._call("getBody", requestId=self._request_id)
            body = (res or {}).get("body") or ""
            if (res or {}).get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", errors="replace")
            self._body = body
        return self._body

    async def json(self) -> Any:
        return json.loads(await self.text())

    async def body(self) -> bytes:
        return (await self.text()).encode("utf-8")


class ElementBox:
    """What `page.query_selector` returns: enough for hover/click helpers."""

    def __init__(self, page: "ExtensionPage", selector: str, box: dict) -> None:
        self._page, self._selector, self._box = page, selector, box

    async def bounding_box(self) -> Optional[dict]:
        return dict(self._box) if self._box else None

    async def inner_text(self) -> str:
        return await self._page.inner_text(self._selector)

    async def click(self) -> None:
        b = self._box
        await self._page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)


# Finds the elements a Locator means, in page order, and says which are
# visible. Mirrors the two Playwright lookups the engines use:
#   placeholder -- <input>/<textarea> whose placeholder contains the text
#   role        -- an element with that ARIA role (links: <a href> too) whose
#                  accessible name (aria-label, else its text) contains `name`
# Both case-insensitive substring matches, Playwright's default (exact=False).
_JS_LOCATE = r"""([kind, text, role]) => {
  const want = (text || "").toLowerCase();
  let els = [];
  if (kind === "placeholder") {
    els = [...document.querySelectorAll("input[placeholder], textarea[placeholder]")]
      .filter(e => (e.getAttribute("placeholder") || "").toLowerCase().includes(want));
  } else {
    const sel = role === "link" ? 'a[href], [role="link"]' : `[role="${role}"]`;
    els = [...document.querySelectorAll(sel)].filter(e => {
      const n = (e.getAttribute("aria-label") || e.innerText || e.textContent || "").trim();
      return !want || n.toLowerCase().includes(want);
    });
  }
  return els.map(e => {
    const r = e.getBoundingClientRect();
    const st = getComputedStyle(e);
    return {x: r.x, y: r.y, width: r.width, height: r.height,
            visible: r.width > 0 && r.height > 0 && st.visibility !== "hidden" && st.display !== "none"};
  });
}"""


class Locator:
    """The slice of Playwright's Locator the Instagram search-box typing uses:
    `.first`, `is_visible()`, `click()`. A click is a REAL mouse click at the
    element's centre (trusted events), as Playwright's is."""

    def __init__(self, page: "ExtensionPage", kind: str, text: str, role: str = "",
                 index: int = 0) -> None:
        self._page, self._kind, self._text, self._role, self._index = page, kind, text, role, index

    @property
    def first(self) -> "Locator":
        return Locator(self._page, self._kind, self._text, self._role, 0)

    def nth(self, index: int) -> "Locator":
        return Locator(self._page, self._kind, self._text, self._role, index)

    async def _box(self) -> Optional[dict]:
        found = await self._page.evaluate(_JS_LOCATE, [self._kind, self._text, self._role])
        found = found or []
        return found[self._index] if len(found) > self._index else None

    async def count(self) -> int:
        return len(await self._page.evaluate(_JS_LOCATE, [self._kind, self._text, self._role]) or [])

    async def is_visible(self) -> bool:
        box = await self._box()
        return bool(box and box.get("visible"))

    async def click(self, timeout: float = 30000, force: bool = False, **_: Any) -> None:
        deadline = time.monotonic() + (timeout or 30000) / 1000
        while True:
            box = await self._box()
            if box and (force or box.get("visible")) and box.get("width") and box.get("height"):
                break
            if time.monotonic() >= deadline:
                raise ExtensionTimeout(
                    f"no visible element for {self._kind} {self._text!r} within {timeout:.0f}ms")
            await asyncio.sleep(0.25)
        await self._page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2,
                                     delay=40)


class Mouse:
    def __init__(self, page: "ExtensionPage") -> None:
        self._page = page
        self.x = 0.0
        self.y = 0.0

    async def move(self, x: float, y: float, steps: int = 1) -> None:
        steps = max(1, int(steps or 1))
        x0, y0 = self.x, self.y
        for i in range(1, steps + 1):
            px = x0 + (x - x0) * i / steps
            py = y0 + (y - y0) * i / steps
            await self._page._call("mouse", type="mouseMoved", x=px, y=py)
        self.x, self.y = float(x), float(y)

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        await self._page._call("mouse", type="mouseWheel", x=self.x, y=self.y,
                               deltaX=delta_x, deltaY=delta_y)

    async def down(self, button: str = "left", click_count: int = 1) -> None:
        await self._page._call("mouse", type="mousePressed", x=self.x, y=self.y,
                               button=button, clickCount=click_count)

    async def up(self, button: str = "left", click_count: int = 1) -> None:
        await self._page._call("mouse", type="mouseReleased", x=self.x, y=self.y,
                               button=button, clickCount=click_count)

    async def click(self, x: float, y: float, button: str = "left", delay: float = 0) -> None:
        await self.move(x, y)
        await self.down(button)
        if delay:
            await asyncio.sleep(delay / 1000)
        await self.up(button)


class Keyboard:
    def __init__(self, page: "ExtensionPage") -> None:
        self._page = page

    async def type(self, text: str, delay: float = 0) -> None:
        for ch in text or "":
            await self._page._call("key", text=ch)
            if delay:
                await asyncio.sleep(delay / 1000)

    async def press(self, key: str, delay: float = 0) -> None:
        await self._page._call("key", key=key)
        if delay:
            await asyncio.sleep(delay / 1000)

    async def insert_text(self, text: str) -> None:
        await self.type(text)


class ExtensionPage:
    def __init__(self, ctx: "ExtensionContext", tab_id: int, url: str = "about:blank") -> None:
        # Only ever compared by identity (request.frame == page.main_frame).
        self.main_frame = object()
        self.context = ctx
        self.tab_id = tab_id
        self._url = url
        self._closed = False
        self._close_reason = ""
        self._listeners: dict[str, list[Callable]] = {}
        self.mouse = Mouse(self)
        self.keyboard = Keyboard(self)
        self.viewport_size: Optional[dict] = None
        # Events arrive on the extension's socket task, but they belong to
        # the sweep that opened this tab: replayed in ITS context, so
        # context-scoped state (Quick searches' separate storage,
        # backend/database/storage_scope.py) follows the work, not the socket.
        self._owner_context = contextvars.copy_context()
        ctx.bridge.on_tab(tab_id, lambda msg: self._owner_context.run(self._on_event, msg))

    # ---------------------------------------------------------------- events

    def _on_event(self, msg: dict) -> None:
        event = msg.get("event")
        if event == "response":
            resp = ExtensionResponse(self, msg)
            for fn in list(self._listeners.get("response", ())):
                fn(resp)
        elif event == "url":
            self._url = msg.get("url") or self._url
            for fn in list(self._listeners.get("framenavigated", ())):
                fn(self)
        elif event == "closed":
            self._closed = True
            self._close_reason = msg.get("reason") or "tab closed"
            for fn in list(self._listeners.get("close", ())):
                fn(self)

    def on(self, event: str, handler: Callable) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Callable) -> None:
        try:
            self._listeners.get(event, []).remove(handler)
        except ValueError:
            pass

    off = remove_listener

    # ---------------------------------------------------------------- basics

    async def _call(self, cmd: str, timeout: Optional[float] = None, **params: Any) -> Any:
        if self._closed:
            raise ExtensionError(f"the Chrome tab is closed ({self._close_reason})")
        return await self.context.bridge.call(cmd, timeout=timeout, tabId=self.tab_id, **params)

    @property
    def url(self) -> str:
        return self._url

    def is_closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.context.bridge.call("closeTab", tabId=self.tab_id, timeout=15)
        except Exception:
            pass
        finally:
            self.context.bridge.off_tab(self.tab_id)
            self.context._forget(self)

    async def goto(self, url: str, wait_until: str = "load", timeout: float = 30000,
                   referer: Optional[str] = None) -> Optional[ExtensionResponse]:
        seconds = (timeout or 30000) / 1000
        res = await self._call(
            "goto", url=url, waitUntil=_WAIT_UNTIL.get(wait_until, "load"),
            timeoutMs=int(seconds * 1000), referrer=referer or "",
            # a little longer than the tab's own wait, so the tab's timeout
            # (with its clearer message) is the one that fires
            timeout=seconds + 10,
        )
        res = res or {}
        self._url = res.get("url") or url
        if res.get("timedOut"):
            raise ExtensionTimeout(f"page did not reach {wait_until} within {seconds:.0f}s: {url}")
        if res.get("status") is None:
            return None
        return ExtensionResponse(self, {
            "url": self._url, "status": res.get("status"), "headers": res.get("headers"),
            "requestId": res.get("requestId"), "resourceType": "document", "method": "GET",
            "mainFrame": True,
        })

    async def evaluate(self, expression: str, arg: Any = _NO_ARG,
                       isolated_context: Any = None) -> Any:
        """Always in the extension's ISOLATED world, whatever
        `isolated_context` asks: the page's own scripts can never see these
        calls. (Same-origin fetch() from there still carries the page's
        cookies and origin.)"""
        res = await self._call("evaluate", expression=_expression(expression, arg))
        return (res or {}).get("value")

    async def wait_for_function(self, expression: str, arg: Any = _NO_ARG,
                                timeout: float = 30000, polling: Any = None) -> Any:
        deadline = time.monotonic() + (timeout or 30000) / 1000
        interval = (polling / 1000) if isinstance(polling, (int, float)) and polling > 0 else 0.25
        while True:
            try:
                value = await self.evaluate(expression, arg)
            except ExtensionError:
                value = None  # mid-navigation: the document is being replaced
            if value:
                return value
            if time.monotonic() >= deadline:
                raise ExtensionTimeout(f"wait_for_function timed out after {timeout:.0f}ms")
            await asyncio.sleep(interval)

    async def wait_for_timeout(self, ms: float) -> None:
        await asyncio.sleep((ms or 0) / 1000)

    async def wait_for_load_state(self, state: str = "load", timeout: float = 30000) -> None:
        want = "complete" if state in ("load", "networkidle") else "interactive"
        js = ("() => document.readyState === 'complete'" if want == "complete"
              else "() => document.readyState !== 'loading'")
        await self.wait_for_function(js, timeout=timeout)

    async def inner_text(self, selector: str) -> str:
        return await self.evaluate(
            "(s) => { const e = document.querySelector(s);"
            " if (!e) throw new Error('no element matches ' + s); return e.innerText; }",
            selector)

    async def text_content(self, selector: str) -> Optional[str]:
        return await self.evaluate(
            "(s) => { const e = document.querySelector(s); return e ? e.textContent : null; }",
            selector)

    async def content(self) -> str:
        return await self.evaluate("() => document.documentElement.outerHTML")

    async def title(self) -> str:
        return await self.evaluate("() => document.title")

    def get_by_placeholder(self, text: str, exact: bool = False) -> Locator:
        return Locator(self, "placeholder", text)

    def get_by_role(self, role: str, name: str = "", exact: bool = False, **_: Any) -> Locator:
        return Locator(self, "role", name, role)

    async def route(self, *_a: Any, **_k: Any) -> None:
        # Request rewriting goes through ExtensionSession.rewrite_requests
        # (the extension's own Fetch filter). Reaching here means that was
        # refused -- an extension older than 0.2.0. Never send the request
        # unchanged instead: say what is wrong.
        raise ExtensionError(
            "this request needs the extension's header rewrite, which your loaded "
            "extension does not have -- open chrome://extensions and click Reload on "
            "Brand-Intel Browser Link (version 0.2.0 or later)")

    async def query_selector(self, selector: str) -> Optional[ElementBox]:
        box = await self.evaluate(
            "(s) => { const e = document.querySelector(s); if (!e) return null;"
            " const r = e.getBoundingClientRect();"
            " return {x: r.x, y: r.y, width: r.width, height: r.height}; }",
            selector)
        return ElementBox(self, selector, box) if box else None

    async def screenshot(self, path: Optional[str] = None, full_page: bool = False,
                         type: str = "png", **_: Any) -> bytes:
        res = await self._call("screenshot", format="jpeg" if type == "jpeg" else "png",
                               fullPage=bool(full_page))
        data = base64.b64decode((res or {}).get("data") or "")
        if path:
            Path(path).write_bytes(data)
        return data

    async def bring_to_front(self) -> None:
        """Deliberately nothing. Each tab is the only, active tab of its own
        window, and the extension's screenshot is Chrome's DevTools capture,
        which does not need the window in front. Focusing it would pull a
        Chrome window over whatever the analyst is working in, on every
        evidence screenshot."""
        return None

    async def wait_for_selector(self, selector: str, timeout: float = 30000,
                                state: str = "attached", **_: Any) -> Optional[ElementBox]:
        """Playwright's wait, by polling: `attached` = in the DOM, `visible` =
        in the DOM with a size."""
        visible = state == "visible"
        await self.wait_for_function(
            "([s, vis]) => { const e = document.querySelector(s); if (!e) return false;"
            " if (!vis) return true; const r = e.getBoundingClientRect();"
            " return r.width > 0 && r.height > 0; }",
            [selector, visible], timeout=timeout)
        return await self.query_selector(selector)


class ExtensionContext:
    # Engines that would otherwise open a browser of their own for part of a
    # job (TikTok's Users-tab pass) check this and stay in the analyst's
    # Chrome instead.
    is_extension = True

    """Stands in for a Playwright BrowserContext: the analyst's Chrome."""

    def __init__(self, platform_id: str = "", bridge: Optional[Bridge] = None) -> None:
        self.platform_id = platform_id
        self.bridge = bridge or default_bridge
        self.pages: list[ExtensionPage] = []

    async def new_page(self) -> ExtensionPage:
        res = await self.bridge.call("newTab", platform=self.platform_id)
        page = ExtensionPage(self, int(res["tabId"]))
        vp = (res or {}).get("viewport")
        if isinstance(vp, dict):
            page.viewport_size = {"width": vp.get("width"), "height": vp.get("height")}
        self.pages.append(page)
        return page

    def _forget(self, page: ExtensionPage) -> None:
        try:
            self.pages.remove(page)
        except ValueError:
            pass

    @property
    def request(self):
        """There is no separate HTTP client here: every request goes out from
        a page in the analyst's Chrome. An engine falling back to one gets
        this error, never a request sent some other way."""
        raise ExtensionError(getattr(self, "rewrite_error", "") or (
            "no out-of-browser requests through the extension -- the in-page "
            "request failed first; see the error before this one"))

    async def cookies(self, urls: Any = None) -> list[dict]:
        """The Chrome profile's cookies for this platform, Playwright-shaped,
        for login checks only. The extension MASKS every value (a non-empty
        cookie arrives as "set"): the analyst's real session tokens never
        leave Chrome, so they cannot end up in this backend's logs or DB."""
        domains = COOKIE_DOMAINS.get(self.platform_id, [])
        if not domains:
            return []
        res = await self.bridge.call("cookies", domains=domains)
        return list((res or {}).get("cookies") or [])

    async def close(self) -> None:
        for page in list(self.pages):
            await page.close()
