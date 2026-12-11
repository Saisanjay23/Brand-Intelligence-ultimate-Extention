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
import math
import random
import time
from pathlib import Path
from typing import Any, Callable, Optional

from backend.shared.logging import get_logger
from backend.extension.bridge import Bridge, ExtensionError, ExtensionTimeout, bridge as default_bridge
from backend.extension.persona import Persona, baseline as persona_baseline, for_chrome as persona_for, typo_for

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

log = get_logger("extension")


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
        await self._page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2,
                                     target_width=min(b["width"], b["height"]) or 40.0)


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
                                     delay=40, target_width=min(box["width"], box["height"]))


# ---------------------------------------------------------------- human input
#
# WHAT A SITE'S OWN SCRIPTS SEE of the mouse and keyboard: every mousemove,
# its coordinates and timing, every wheel event and its delta, every key and
# the gap before it. Meta and X record these. The input below is shaped like
# a person's, because the unshaped version was not:
#   * the cursor started at (0,0) and teleported in straight lines, and every
#     wheel event fired at the top-left corner, over nothing;
#   * a scroll was ONE wheel event of 700-1100 px -- a real wheel sends
#     ~100 px notches, in flicks, with pauses between them;
#   * keys went in with no gap at all.

_NOTCH = 100          # px per wheel notch (Chrome on Windows at 100% scale)


def _bezier(t: float, p0: float, p1: float, p2: float, p3: float) -> float:
    u = 1 - t
    return u * u * u * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t * t * t * p3


class Mouse:
    """Playwright's `page.mouse`, moving like a hand: curved paths that ease
    in and out, wheel scrolling in notches, clicks with a real hold. The
    cursor's position belongs to the TAB and survives page changes in it
    (see ExtensionContext's tab reuse), as a real cursor does.

    HOW is the persona's (persona.py): how long a move takes (Fitts's law),
    whether it overshoots, wheel or trackpad, how long the button is held."""

    def __init__(self, page: "ExtensionPage") -> None:
        self._page = page
        self.x: Optional[float] = None
        self.y: Optional[float] = None

    @property
    def _p(self) -> Persona:
        return getattr(self._page, "persona", None) or persona_baseline()

    def _size(self) -> tuple[float, float]:
        vp = getattr(self._page, "viewport_size", None) or {}
        return float(vp.get("width") or 1260), float(vp.get("height") or 780)

    async def _place(self) -> None:
        """The cursor's first position in a tab: somewhere in the content,
        never the (0,0) corner."""
        if self.x is None or self.y is None:
            w, h = self._size()
            self.x = random.uniform(0.3, 0.7) * w
            self.y = random.uniform(0.3, 0.65) * h
            await self._page._call("mouse", type="mouseMoved", x=self.x, y=self.y)

    async def move(self, x: float, y: float, steps: int = 1, target_width: float = 40.0) -> None:
        """To (x, y) along a curve, eased, at this persona's pace. `steps`
        (the Playwright argument) is a floor on the number of points.

        The time a move takes follows Fitts's law -- a + b*log2(D/W + 1) --
        so a long move to a small target is slower than a short one to a big
        target, as a hand's is. Some long moves overshoot a little and come
        back, as a hand's do."""
        await self._place()
        x0, y0 = float(self.x), float(self.y)
        dist = math.hypot(x - x0, y - y0)
        if dist < 2:
            self.x, self.y = float(x), float(y)
            return
        p = self._p
        if dist > 150 and random.random() < p.overshoot_rate:
            past = random.uniform(0.03, 0.08)
            ox = x + (x - x0) * past + random.uniform(-4, 4)
            oy = y + (y - y0) * past + random.uniform(-4, 4)
            await self._path(x0, y0, ox, oy, steps, target_width * 3)
            await asyncio.sleep(random.uniform(0.05, 0.16))
            await self._path(ox, oy, x, y, 1, target_width)
        else:
            await self._path(x0, y0, x, y, steps, target_width)
        self.x, self.y = float(x), float(y)

    async def _path(self, x0: float, y0: float, x: float, y: float,
                    steps: int, target_width: float) -> None:
        p = self._p
        dist = math.hypot(x - x0, y - y0)
        seconds = p.fitts_a_s + p.fitts_b_s * math.log2(dist / max(4.0, target_width) + 1)
        seconds *= random.uniform(0.85, 1.15)
        n = max(int(steps or 1), min(45, max(6, int(seconds * p.move_hz))))
        bend = min(120.0, dist * 0.3)
        c1x = x0 + (x - x0) * random.uniform(0.15, 0.4) + random.uniform(-bend, bend)
        c1y = y0 + (y - y0) * random.uniform(0.15, 0.4) + random.uniform(-bend, bend)
        c2x = x0 + (x - x0) * random.uniform(0.6, 0.85) + random.uniform(-bend, bend) * 0.5
        c2y = y0 + (y - y0) * random.uniform(0.6, 0.85) + random.uniform(-bend, bend) * 0.5
        tick = seconds / n
        for i in range(1, n + 1):
            t = i / n
            e = t * t * (3 - 2 * t)                 # ease in and out
            px, py = _bezier(e, x0, c1x, c2x, x), _bezier(e, y0, c1y, c2y, y)
            if i < n:
                px += random.uniform(-0.8, 0.8)
                py += random.uniform(-0.8, 0.8)
            else:
                px, py = x, y
            await self._page._call("mouse", type="mouseMoved", x=round(px, 1), y=round(py, 1))
            await asyncio.sleep(tick * random.uniform(0.75, 1.25))

    async def wander(self) -> None:
        """A small idle drift, the way a resting hand moves the cursor."""
        await self._place()
        w, h = self._size()
        tx = min(w - 20, max(20, float(self.x) + random.uniform(-180, 180)))
        ty = min(h - 20, max(20, float(self.y) + random.uniform(-120, 120)))
        await self.move(tx, ty, target_width=120)

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        """A scroll of about (delta_x, delta_y) px, with the cursor over the
        content, sent the way this persona's device sends it: a WHEEL in
        ~100 px notches, in quick flicks with a short rest between; a
        TRACKPAD in bursts of small deltas that ease out. Now and then the
        reader scrolls back up to look again, and then on down -- the net
        distance is the one asked for."""
        await self._place()
        w, h = self._size()
        if not (40 <= float(self.x) <= w - 40 and 60 <= float(self.y) <= h - 40):
            await self.move(random.uniform(0.35, 0.65) * w, random.uniform(0.35, 0.6) * h,
                            target_width=300)
        p = self._p
        for axis, total in (("deltaY", delta_y), ("deltaX", delta_x)):
            if not total:
                continue
            await self._scroll(axis, total)
            if axis == "deltaY" and total >= 300 and random.random() < p.scroll_back_rate:
                back = _NOTCH * random.randint(1, 2)
                await asyncio.sleep(random.uniform(0.2, 0.6))
                await self._scroll(axis, -back)
                await asyncio.sleep(random.uniform(0.4, 1.2))   # reading it again
                await self._scroll(axis, back)

    async def _scroll(self, axis: str, total: float) -> None:
        if self._p.scroll_device == "trackpad":
            await self._swipe(axis, total)
        else:
            await self._notches(axis, total)

    async def _notches(self, axis: str, total: float) -> None:
        lo, hi = self._p.flick_notches
        notches = max(1, round(abs(total) / _NOTCH))
        sign = 1 if total > 0 else -1
        flick = random.randint(lo, hi)
        for i in range(notches):
            params = {"deltaX": 0, "deltaY": 0}
            params[axis] = sign * _NOTCH
            await self._page._call("mouse", type="mouseWheel", x=self.x, y=self.y, **params)
            flick -= 1
            if flick <= 0 and i < notches - 1:
                await asyncio.sleep(random.uniform(0.12, 0.38))
                flick = random.randint(lo, hi)
            else:
                await asyncio.sleep(random.uniform(0.018, 0.055))

    async def _swipe(self, axis: str, total: float) -> None:
        """Trackpad: each swipe is a burst of small deltas, ~60 per second,
        largest first and easing out (the momentum tail); a pause between
        swipes. The deltas add up to `total` exactly."""
        sign = 1 if total > 0 else -1
        remaining = int(round(abs(total)))
        while remaining > 0:
            swipe = min(remaining, int(random.uniform(180, 520)))
            if remaining - swipe < 60:
                swipe = remaining
            n = random.randint(10, 22)
            weights = [(1 - i / n) ** 1.6 + 0.04 for i in range(n)]
            scale = swipe / sum(weights)
            deltas = [max(1, int(wt * scale)) for wt in weights]
            deltas[0] += swipe - sum(deltas)        # exact total
            for d in deltas:
                params = {"deltaX": 0, "deltaY": 0}
                params[axis] = sign * d
                await self._page._call("mouse", type="mouseWheel", x=self.x, y=self.y, **params)
                await asyncio.sleep(random.uniform(0.012, 0.02))
            remaining -= swipe
            if remaining > 0:
                await asyncio.sleep(random.uniform(0.15, 0.55))

    async def down(self, button: str = "left", click_count: int = 1) -> None:
        await self._place()
        await self._page._call("mouse", type="mousePressed", x=self.x, y=self.y,
                               button=button, clickCount=click_count)

    async def up(self, button: str = "left", click_count: int = 1) -> None:
        await self._place()
        await self._page._call("mouse", type="mouseReleased", x=self.x, y=self.y,
                               button=button, clickCount=click_count)

    async def click(self, x: float, y: float, button: str = "left", delay: float = 0,
                    target_width: float = 40.0) -> None:
        # Not dead centre: a person lands a few pixels off.
        p = self._p
        spread = min(p.landing_px, max(1.0, target_width / 4))
        await self.move(x + random.uniform(-spread, spread),
                        y + random.uniform(-spread * 0.7, spread * 0.7),
                        target_width=target_width)
        await asyncio.sleep(random.uniform(*p.pre_click_s))
        await self.down(button)
        await asyncio.sleep((delay / 1000) if delay else random.uniform(*p.click_hold_s))
        await self.up(button)


class Keyboard:
    """Playwright's `page.keyboard`. With no `delay` asked for, keys go in at
    this persona's uneven pace (a little slower after a space), and now and
    then a letter's neighbour goes in first and is taken back with Backspace,
    as a typist's does. The text that ends up in the box is always `text`."""

    def __init__(self, page: "ExtensionPage") -> None:
        self._page = page

    @property
    def _p(self) -> Persona:
        return getattr(self._page, "persona", None) or persona_baseline()

    def _gap(self, ch: str) -> float:
        p = self._p
        gap = random.lognormvariate(math.log(p.key_gap_s), p.key_sigma)
        if ch == " ":
            gap += random.uniform(0.02, p.space_pause_s)
        return min(0.45, gap)

    async def type(self, text: str, delay: float = 0) -> None:
        p = self._p
        for i, ch in enumerate(text or ""):
            if not delay and i and random.random() < p.typo_rate:
                wrong = typo_for(ch, random)
                if wrong:
                    await self._page._call("key", text=wrong)
                    await asyncio.sleep(random.uniform(0.18, 0.5))   # noticing it
                    await self._page._call("key", key="Backspace")
                    await asyncio.sleep(self._gap(ch))
            await self._page._call("key", text=ch)
            await asyncio.sleep((delay / 1000) if delay else self._gap(ch))

    async def press(self, key: str, delay: float = 0) -> None:
        await self._page._call("key", key=key)
        await asyncio.sleep((delay / 1000) if delay else random.uniform(0.04, 0.12))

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
        elif event == "dialog":
            # The extension closed a pop-up (alert / confirm / "Leave site?")
            # so it could not freeze the tab; worth knowing it was there.
            log.info(f"tab {self.tab_id}: the page opened a {msg.get('kind')} dialog "
                     f"({(msg.get('message') or '')[:120]!r}) -- closed it")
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
    def persona(self) -> Optional[Persona]:
        """The habits of the person at this tab's Chrome (persona.py)."""
        return getattr(self.context, "persona", None)

    @property
    def url(self) -> str:
        return self._url

    def is_closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        """Done with this page. The TAB is kept for the next page this worker
        opens (see ExtensionContext.new_page) -- a person browses on in the
        same tab rather than opening a new window for every profile -- and
        only really closed when the whole context is."""
        if self._closed:
            return
        self._closed = True
        self.context.bridge.off_tab(self.tab_id)
        self.context._forget(self)
        if self.context._keep(self):
            return
        try:
            await self.context.bridge.call("closeTab", tabId=self.tab_id, timeout=15)
        except Exception:
            pass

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

    # Tabs kept open between pages for reuse; beyond this they are closed.
    MAX_IDLE_TABS = 1

    def __init__(self, platform_id: str = "", bridge: Optional[Bridge] = None) -> None:
        self.platform_id = platform_id
        self.bridge = bridge or default_bridge
        # The habits of the person at this Chrome (persona.py): every page
        # in it moves, scrolls and types the same way.
        self.persona: Persona = persona_for(getattr(self.bridge, "name", "") or "")
        self.pages: list[ExtensionPage] = []
        # (tab id, url it is on, its cursor, its viewport) of finished pages.
        self._idle: list[tuple[int, str, tuple, Optional[dict]]] = []
        self._closing = False

    def _keep(self, page: ExtensionPage) -> bool:
        """Park a finished page's tab for reuse, unless the context is
        closing or enough are parked already."""
        if self._closing or len(self._idle) >= self.MAX_IDLE_TABS:
            return False
        self._idle.append((page.tab_id, page.url, (page.mouse.x, page.mouse.y), page.viewport_size))
        return True

    async def new_page(self) -> ExtensionPage:
        """A page to work in: the tab this worker last finished with if it
        is still open (so the next profile loads in the same tab, with the
        cursor where it was -- what a person does), else a new one."""
        while self._idle:
            tab_id, url, (mx, my), vp = self._idle.pop()
            try:
                await self.bridge.call("evaluate", tabId=tab_id, expression="1", timeout=10)
            except Exception:
                continue                     # closed while parked: open a new one
            page = ExtensionPage(self, tab_id, url=url)
            page.mouse.x, page.mouse.y = mx, my
            page.viewport_size = vp
            self.pages.append(page)
            return page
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
        self._closing = True
        for page in list(self.pages):
            await page.close()
        idle, self._idle = self._idle, []
        for tab_id, *_ in idle:
            try:
                await self.bridge.call("closeTab", tabId=tab_id, timeout=15)
            except Exception:
                pass
