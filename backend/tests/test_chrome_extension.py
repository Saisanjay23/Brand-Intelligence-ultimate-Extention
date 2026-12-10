"""The Brand-Intel Chrome extension link (backend/extension/).

What is proved here, with a simulated extension and no browser:
  * the REAL, unchanged X discovery engine runs end to end on an extension
    tab -- page load, its own SearchTimeline responses, scrolling, a clean
    `exhausted` finish -- and finds exactly the accounts X sent;
  * losing the tab mid-sweep is never a clean finish;
  * a sweep never starts when the extension is gone or the Chrome is logged
    out, and readiness says so by name;
  * only a chrome-extension origin holding the pairing token may connect.

What is NOT proved here: real Chrome behaviour (throttling, the debugger bar,
X's live payloads). That needs the live check described in
chrome-extension/README.md.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.config.settings import settings
from backend.extension import bridge as bridge_mod
from backend.extension.bridge import Bridge, ExtensionDisconnected, ExtensionError
from backend.extension.page import ExtensionContext, _expression
from backend.extension.session import ExtensionSession, NotLoggedIn
from backend.platforms.scan_options import DiscoveryOptions
from backend.platforms.twitter import discovery_engine as XD

_real_sleep = asyncio.sleep


async def _fast_sleep(_delay=0, *a, **k):
    await _real_sleep(0)


# --------------------------------------------------------------- fixtures

def _timeline(handles, cursor):
    """A SearchTimeline body in X's current shape (fields under `core`)."""
    entries = [{
        "entryId": f"user-{i}",
        "content": {"itemContent": {"user_results": {"result": {
            "__typename": "User", "rest_id": f"id-{h}",
            "core": {"screen_name": h, "name": h.title(),
                     "created_at": "Wed Jan 01 00:00:00 +0000 2020"},
            "legacy": {"followers_count": 5, "friends_count": 1, "statuses_count": 3},
            "avatar": {"image_url": f"https://pbs.twimg.com/profile_images/{i}/a_normal.jpg"},
        }}}},
    } for i, h in enumerate(handles)]
    entries.append({"entryId": "cursor-bottom", "content": {
        "__typename": "TimelineTimelineCursor", "cursorType": "Bottom", "value": cursor}})
    return json.dumps({"data": {"search_by_raw_query": {"search_timeline": {"timeline": {
        "instructions": [{"type": "TimelineAddEntries", "entries": entries}]}}}}})


SEARCH_RESPONSE_URL = "https://x.com/i/api/graphql/abc123/SearchTimeline?variables=%7B%7D"


class FakeExtension:
    """Speaks the extension's side of the protocol to a Bridge.

    `pages` are SearchTimeline bodies: the first is served on page load, each
    later one on the first wheel tick of a scroll (a mouse move followed by
    wheel ticks, as natural_scroll_down sends). `close_on_scroll` makes the
    tab vanish on the first scroll instead, as if the analyst closed it."""

    def __init__(self, bridge: Bridge, pages=(), cookies=(), close_on_scroll=False):
        self.bridge = bridge
        self.pages = list(pages)
        self.cookies = list(cookies)
        self.close_on_scroll = close_on_scroll
        self.bodies: dict[str, str] = {}
        self.expressions: list[str] = []
        self.gotos: list[dict] = []
        self.closed_tabs: list[int] = []
        self._armed = False
        self._next_tab = 10
        self._req = 0

    async def connect(self):
        async def send(text):
            msg = json.loads(text)
            asyncio.get_running_loop().call_soon(self._handle, msg)

        async def close():
            pass

        await self.bridge.attach(send, close, {"version": "test"})

    def _answer(self, msg, result=None, error=None):
        out = {"id": msg["id"], "ok": error is None}
        out["result" if error is None else "error"] = result if error is None else error
        self.bridge.feed(json.dumps(out))

    def _serve_page(self, tab_id):
        if not self.pages:
            return
        self._req += 1
        rid = f"r{self._req}"
        self.bodies[rid] = self.pages.pop(0)
        self.bridge.feed(json.dumps({
            "event": "response", "tabId": tab_id, "requestId": rid, "url": SEARCH_RESPONSE_URL,
            "status": 200, "resourceType": "XHR", "method": "GET", "headers": {}}))

    def _evaluate(self, expr):
        self.expressions.append(expr)
        if "cloneNode" in expr:
            return ""                       # X's own chrome: no wall wording
        if "innerText.length > 400" in expr:
            return True
        if "scrollHeight" in expr:
            return {"scrollY": 0, "scrollHeight": 4000, "innerHeight": 900}
        if "innerWidth" in expr:
            return {"width": 1280, "height": 900}
        if "getBoundingClientRect" in expr:
            return {"x": 100, "y": 200, "width": 400, "height": 80}
        if "UserCell" in expr:
            return []
        return ""

    def _handle(self, msg):
        cmd, tab = msg["cmd"], msg.get("tabId")
        if cmd == "newTab":
            self._next_tab += 1
            return self._answer(msg, {"tabId": self._next_tab, "viewport": {"width": 1280, "height": 900}})
        if cmd == "goto":
            self.gotos.append(msg)
            self._answer(msg, {"url": msg["url"], "status": 200, "requestId": "doc"})
            self.bridge.feed(json.dumps({"event": "url", "tabId": tab, "url": msg["url"]}))
            return self._serve_page(tab)
        if cmd == "evaluate":
            return self._answer(msg, {"value": self._evaluate(msg["expression"])})
        if cmd == "getBody":
            return self._answer(msg, {"body": self.bodies.get(msg["requestId"], ""), "base64Encoded": False})
        if cmd == "mouse":
            if msg["type"] == "mouseMoved":
                self._armed = True
            elif msg["type"] == "mouseWheel" and self._armed:
                self._armed = False
                if self.close_on_scroll:
                    self._answer(msg, {})
                    return self.bridge.feed(json.dumps(
                        {"event": "closed", "tabId": tab, "reason": "the tab was closed"}))
                self._serve_page(tab)
            return self._answer(msg, {})
        if cmd == "closeTab":
            self.closed_tabs.append(tab)
            return self._answer(msg, {})
        if cmd == "cookies":
            return self._answer(msg, {"cookies": self.cookies})
        return self._answer(msg, error=f"unknown command {cmd}")


def _opts(**kw):
    base = dict(settle=0.5, page_wait=0.3, patience=4, timeout=5, max_seconds=60)
    base.update(kw)
    return DiscoveryOptions(**base)


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)


# --------------------------------------------------------------- evaluate

class TestEvaluateFollowsPlaywrightsRule:
    def test_a_function_is_called_with_its_argument(self):
        e = _expression("(sels) => sels.length", ["a", "b"])
        assert '__f(["a", "b"])' in e and e.startswith("(async () =>")

    def test_a_function_with_no_argument_is_called_bare(self):
        assert "__f()" in _expression("() => 1")

    def test_a_plain_expression_is_awaited_not_called(self):
        e = _expression("window.scrollTo(0, 0);")
        assert "(window.scrollTo(0, 0)\n)" in e and "await __f" in e


# ------------------------------------------------ the real X engine, end to end

class TestXDiscoveryRunsOnTheExtension:
    @pytest.mark.asyncio
    async def test_sweep_reads_every_page_and_finishes_exhausted(self, fast):
        b = Bridge()
        ext = FakeExtension(b, pages=[
            _timeline(["acme_one", "acme_two"], "CUR-A"),
            _timeline(["acme_three"], "CUR-B"),
            _timeline([], "CUR-B"),        # X's empty last answer
        ])
        await ext.connect()

        ctx = ExtensionContext("twitter", b)
        sweep = await XD.Discovery(_opts(), ctx).sweep("acme")

        assert [u.handle for u in sweep.users] == ["acme_one", "acme_two", "acme_three"]
        assert sweep.stopped == "exhausted" and sweep.complete is True
        assert sweep.source == "graphql" and len(sweep.hits) == 3
        # it searched the People tab for the keyword; the tab is KEPT for the
        # next page (a person browses on in the same tab) and closed only
        # when the run is over
        assert ext.gotos[0]["url"] == XD.SEARCH_URL.format(q="acme")
        assert ext.closed_tabs == []
        await ctx.close()
        assert ext.closed_tabs == [11]
        # every script ran through the isolated-world wrapper
        assert ext.expressions and all(e.startswith("(async () =>") for e in ext.expressions)

    @pytest.mark.asyncio
    async def test_a_tab_closed_mid_sweep_is_never_a_clean_finish(self, fast):
        b = Bridge()
        ext = FakeExtension(b, pages=[_timeline(["acme_one"], "CUR-A")], close_on_scroll=True)
        await ext.connect()

        sweep = await XD.Discovery(_opts(), ExtensionContext("twitter", b)).sweep("acme")

        assert sweep.complete is False
        assert sweep.stopped in ("stalled", "error", "empty-unconfirmed")
        assert [u.handle for u in sweep.users] == ["acme_one"]   # what it had is kept

    @pytest.mark.asyncio
    async def test_extension_going_away_fails_waiting_commands_loudly(self):
        b = Bridge()

        async def send(_text):
            pass  # never answers

        async def close():
            pass

        conn = await b.attach(send, close, {})
        call = asyncio.ensure_future(b.call("newTab", timeout=5))
        await _real_sleep(0)
        b.detach(conn, "extension disconnected (code 1006)")
        with pytest.raises(ExtensionDisconnected):
            await call

    @pytest.mark.asyncio
    async def test_a_closed_tab_refuses_further_commands(self):
        b = Bridge()
        ext = FakeExtension(b)
        await ext.connect()
        page = await ExtensionContext("twitter", b).new_page()
        b.feed(json.dumps({"event": "closed", "tabId": page.tab_id, "reason": "the tab was closed"}))
        assert page.is_closed()
        with pytest.raises(ExtensionError, match="tab was closed"):
            await page.evaluate("() => 1")


# ---------------------------------------------------- never run blind

class TestSessionRefusesToRunBlind:
    @pytest.mark.asyncio
    async def test_no_extension_connected(self):
        with pytest.raises(ExtensionDisconnected, match="not connected"):
            await ExtensionSession(_opts(), "twitter", bridge=Bridge()).start()

    @pytest.mark.asyncio
    async def test_chrome_logged_out_of_x(self):
        b = Bridge()
        await FakeExtension(b, cookies=[
            {"name": "guest_id", "value": "set", "domain": ".x.com", "path": "/"}]).connect()
        with pytest.raises(NotLoggedIn, match="auth_token"):
            await ExtensionSession(_opts(), "twitter", bridge=b).start()

    @pytest.mark.asyncio
    async def test_chrome_logged_in_to_x(self):
        b = Bridge()
        await FakeExtension(b, cookies=[
            {"name": "auth_token", "value": "set", "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": "set", "domain": ".x.com", "path": "/"}]).connect()
        s = await ExtensionSession(_opts(), "twitter", bridge=b).start()
        assert s.ctx.platform_id == "twitter"


class TestReadiness:
    @pytest.mark.asyncio
    async def test_skipped_with_the_reason_when_not_connected(self, monkeypatch):
        from backend.discovery import runner as R
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter")
        monkeypatch.setattr(R, "extension_bridge", Bridge())
        ready, skipped = await R.discovery_runner.platform_readiness(["twitter"])
        assert ready == [] and "extension is not connected" in skipped["twitter"]

    @pytest.mark.asyncio
    async def test_ready_when_connected_whatever_the_pool_says(self, monkeypatch):
        from backend.discovery import runner as R
        b = Bridge()
        await FakeExtension(b).connect()
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter")
        monkeypatch.setattr(R, "extension_bridge", b)
        ready, skipped = await R.discovery_runner.platform_readiness(["twitter"])
        assert ready == ["twitter"] and not skipped

    @pytest.mark.asyncio
    async def test_a_brief_reconnect_is_waited_for_not_refused(self, monkeypatch):
        # The extension drops and re-opens its link for a moment when it is
        # reloaded or its settings are saved; a run started then must wait.
        from backend.discovery import runner as R
        b = Bridge()
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter")
        monkeypatch.setattr(R, "extension_bridge", b)
        monkeypatch.setattr(bridge_mod, "RECONNECT_GRACE_S", 5.0)

        async def back_soon():
            await asyncio.sleep(0.3)
            await FakeExtension(b).connect()

        task = asyncio.create_task(back_soon())
        ready, skipped = await R.discovery_runner.platform_readiness(["twitter"])
        await task
        assert ready == ["twitter"] and not skipped

    def test_other_platforms_are_untouched(self, monkeypatch):
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter")
        assert bridge_mod.uses_extension("twitter")
        assert not bridge_mod.uses_extension("facebook")
        assert not bridge_mod.uses_extension("instagram")


# ------------------------------------------------------- who may connect

@pytest.fixture
def ws_app(monkeypatch):
    from backend.api import extension as api_ext
    monkeypatch.setattr(settings, "extension_token", "pair-secret")
    fresh = Bridge()
    monkeypatch.setattr(api_ext, "bridge", fresh)
    app = FastAPI()
    app.include_router(api_ext.router)
    return TestClient(app), fresh


EXT_ORIGIN = {"origin": "chrome-extension://abcdefghijklmnop"}


class TestOnlyThePairedExtensionConnects:
    def test_a_web_page_origin_is_refused(self, ws_app):
        client, _ = ws_app
        with pytest.raises(WebSocketDisconnect) as e:
            with client.websocket_connect("/extension/ws", headers={"origin": "https://evil.example"}) as ws:
                ws.receive_text()
        assert e.value.code == 4403

    def test_a_wrong_token_is_refused(self, ws_app):
        client, b = ws_app
        with client.websocket_connect("/extension/ws", headers=EXT_ORIGIN) as ws:
            ws.send_text(json.dumps({"type": "hello", "token": "guess"}))
            assert json.loads(ws.receive_text())["type"] == "refused"
        assert not b.connected

    def test_the_right_token_connects(self, ws_app):
        client, b = ws_app
        with client.websocket_connect("/extension/ws", headers=EXT_ORIGIN) as ws:
            ws.send_text(json.dumps({"type": "hello", "token": "pair-secret", "version": "0.1.0"}))
            assert json.loads(ws.receive_text())["type"] == "welcome"
            assert b.connected and b.status()["extension_version"] == "0.1.0"
            assert "token" not in json.dumps(b.status())
        assert not b.connected   # closing the socket unplugs it


# ------------------------------------------- X's newer login door (live 2026-12-10)

NEW_LOGIN_DOOR = ("https://x.com/i/jf/onboarding/web?redirect_after_login="
                  "%2Fsearch%3Fq%3Dcyfirma&mode=login")


class TestXNewLoginDoorIsALogin:
    @pytest.mark.asyncio
    async def test_discovery_names_it_login(self):
        page = SimpleNamespace(url=NEW_LOGIN_DOOR)
        assert await XD._x_session_blocked(page, have_results=False) == "login"

    def test_analysis_names_it_login(self):
        from backend.platforms.twitter import analysis_engine as XA
        assert XA._on_login_page(NEW_LOGIN_DOOR)
        assert not XA._on_login_page("https://x.com/jfonboarding")   # a profile, not the door
