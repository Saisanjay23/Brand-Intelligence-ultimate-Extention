"""Instagram discovery stealth, 2026-12-09.

1. The app User-Agent for the deep search is swapped inside the browser's own
   request filter (Session.rewrite_requests), not with a page route that
   switched the HTTP cache off for the search tab.
2. Each keyword is first typed into instagram.com's own search box, so every
   deep search sits behind the ordinary web search a person makes. Best
   effort: it never fails a sweep, and an unrecognised answer is "unknown"
   (None), never "found nobody" ([]).
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest

from backend.platforms.instagram import discovery_engine as ig
from backend.platforms.instagram.discovery_engine import (
    APP_UA_PATHS, MOBILE_UA, SEARCH_BOX_QUERY, Discovery, app_request_headers,
    search_box_query_text, search_box_users, web_search_users,
)
from backend.stealth.browser import Session


def _box_payload(*names):
    return {"data": {"xdt_api__v1__fbsearch__topsearch_connection": {
        "users": [{"user": {"username": n, "pk": str(i), "full_name": n.title()}}
                  for i, n in enumerate(names)]}}}


# -- pure helpers -------------------------------------------------------------

class TestAppRequestHeaders:
    def test_swaps_the_user_agent_and_drops_client_hints_only(self):
        out = app_request_headers({
            "user-agent": "Mozilla/5.0 Chrome", "sec-ch-ua": '"Chrome";v="142"',
            "sec-ch-ua-platform": '"Windows"', "cookie": "sessionid=s",
            "sec-fetch-site": "same-origin", "x-ig-app-id": "936619743392459",
        }, ua="Instagram 219 Android (x)")
        assert out["User-Agent"] == "Instagram 219 Android (x)"
        assert not [k for k in out if k.lower().startswith("sec-ch-ua")]
        assert "user-agent" not in out
        assert out["cookie"] == "sessionid=s"
        assert out["sec-fetch-site"] == "same-origin"
        assert out["x-ig-app-id"] == "936619743392459"

    def test_no_ua_given_falls_back_to_the_default_app_ua(self):
        assert app_request_headers({})["User-Agent"] == MOBILE_UA


class TestSearchBoxParsing:
    def test_reads_users_and_drops_duplicates(self):
        blob = _box_payload("cyfirma", "Cyfirma", "cyfirma_india")
        assert [u.username for u in search_box_users(blob)] == ["cyfirma", "cyfirma_india"]

    @pytest.mark.parametrize("blob", [None, {}, {"data": None}, {"data": {"other": 1}}, []])
    def test_unknown_shapes_give_nothing_and_never_raise(self, blob):
        assert search_box_users(blob) == []

    def test_reads_the_typed_text_from_the_form_body(self):
        body = urlencode({"variables": json.dumps({"data": {"query": "rak airport"}})})
        assert search_box_query_text(body) == "rak airport"
        assert search_box_query_text("") is None
        assert search_box_query_text("variables=notjson") is None


class TestWebFallbackUsesTheTypedAnswer:
    @pytest.mark.asyncio
    async def test_typed_answer_is_returned_without_any_request(self):
        get = AsyncMock()
        users = search_box_users(_box_payload("a", "b"))
        assert [u.username for u in await web_search_users(None, "x", get=get, typed=users)] == ["a", "b"]
        get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_a_typed_answer_the_old_request_still_runs(self):
        res = SimpleNamespace(status=404, text="<html>", ok=False)
        get = AsyncMock(return_value=res)
        with pytest.raises(Exception):
            await web_search_users(None, "x", get=get, typed=None)
        get.assert_awaited_once()


# -- the browser-level rewrite --------------------------------------------------

def _bare_session(cdp=None):
    s = Session.__new__(Session)
    s._cdp = cdp
    s._header_rules = []
    s.load_images = True
    return s


class TestSessionRewriteRequests:
    @pytest.mark.asyncio
    async def test_without_the_native_filter_it_declines_so_the_route_is_used(self):
        s = _bare_session(cdp=None)
        assert await s.rewrite_requests(APP_UA_PATHS, app_request_headers) is False
        assert s._header_rules == []

    @pytest.mark.asyncio
    async def test_registers_the_paths_with_chrome(self):
        cdp = SimpleNamespace(send=AsyncMock())
        s = _bare_session(cdp)
        assert await s.rewrite_requests(APP_UA_PATHS, app_request_headers) is True
        method, params = cdp.send.await_args.args
        assert method == "Fetch.enable"
        urls = [p["urlPattern"] for p in params["patterns"]]
        for path in APP_UA_PATHS:
            assert f"*{path}*" in urls
        # the tracker filter is still there
        assert any(p.get("resourceType") == "Media" for p in params["patterns"])

    @pytest.mark.asyncio
    async def test_a_chrome_refusal_undoes_the_rule(self):
        cdp = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("closed")))
        s = _bare_session(cdp)
        assert await s.rewrite_requests(APP_UA_PATHS, app_request_headers) is False
        assert s._header_rules == []

    @pytest.mark.asyncio
    async def test_a_matching_request_continues_with_rewritten_headers(self):
        cdp = SimpleNamespace(send=AsyncMock())
        s = _bare_session(cdp)
        await s.rewrite_requests(APP_UA_PATHS, lambda h: app_request_headers(h, ua="APP/1"))
        cdp.send.reset_mock()
        await s._on_paused(cdp, {"requestId": "r1", "resourceType": "Fetch", "request": {
            "url": "https://www.instagram.com/api/v1/fbsearch/topsearch_flat/?query=x",
            "headers": {"User-Agent": "Chrome", "sec-ch-ua": "x", "Cookie": "sessionid=s"}}})
        method, params = cdp.send.await_args.args
        assert method == "Fetch.continueRequest" and params["requestId"] == "r1"
        sent = {h["name"]: h["value"] for h in params["headers"]}
        assert sent == {"Cookie": "sessionid=s", "User-Agent": "APP/1"}

    @pytest.mark.asyncio
    async def test_other_requests_are_untouched(self):
        cdp = SimpleNamespace(send=AsyncMock())
        s = _bare_session(cdp)
        await s.rewrite_requests(APP_UA_PATHS, lambda h: {"User-Agent": "APP/1"})
        cdp.send.reset_mock()
        await s._on_paused(cdp, {"requestId": "r2", "resourceType": "Script", "request": {
            "url": "https://www.instagram.com/static/app.js", "headers": {"User-Agent": "Chrome"}}})
        cdp.send.assert_awaited_once_with("Fetch.continueRequest", {"requestId": "r2"})


# -- typing into the search box -------------------------------------------------

class _FakeTab:
    """Just enough of a Playwright page for `_type_in_search_box`."""

    def __init__(self, keyword, payload=None, fail=False, answer_for=None):
        self.keyword, self.payload, self.fail = keyword, payload, fail
        self.answer_for = answer_for if answer_for is not None else keyword
        self.typed = ""
        self.listeners = []
        self.box = SimpleNamespace(is_visible=AsyncMock(return_value=True),
                                   click=AsyncMock(side_effect=RuntimeError("no box") if fail else None))
        self.keyboard = SimpleNamespace(press=AsyncMock(), type=self._type)

    def on(self, _ev, fn):
        self.listeners.append(fn)

    def remove_listener(self, _ev, fn):
        self.listeners.remove(fn)

    def get_by_placeholder(self, _text):
        return SimpleNamespace(first=self.box)

    def get_by_role(self, *_a, **_kw):
        return SimpleNamespace(first=SimpleNamespace(click=AsyncMock()))

    async def _type(self, ch):
        self.typed += ch
        if self.typed == self.keyword and self.payload is not None:
            body = urlencode({"variables": json.dumps({"data": {"query": self.answer_for}})})
            resp = SimpleNamespace(
                url="https://www.instagram.com/api/graphql",
                request=SimpleNamespace(headers={"x-fb-friendly-name": SEARCH_BOX_QUERY}, post_data=body),
                text=AsyncMock(return_value=json.dumps(self.payload)))
            for fn in list(self.listeners):
                fn(resp)


@pytest.fixture
def fast_sleep(monkeypatch):
    real = asyncio.sleep

    async def _fast(*_a, **_kw):
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", _fast)


def _disc(tab):
    d = Discovery(SimpleNamespace(max_pages=1, max_results=0, timeout=5), MagicMock())
    d._search_tab = AsyncMock(return_value=tab)
    return d


class TestTypeInSearchBox:
    @pytest.mark.asyncio
    async def test_types_the_keyword_and_returns_what_the_box_showed(self, fast_sleep):
        tab = _FakeTab("cyfirma", _box_payload("cyfirma", "cyfirma_jp"))
        users = await _disc(tab)._type_in_search_box("cyfirma")
        assert tab.typed == "cyfirma"
        assert [u.username for u in users] == ["cyfirma", "cyfirma_jp"]
        assert tab.listeners == []          # listener removed

    @pytest.mark.asyncio
    async def test_no_recognised_answer_is_unknown_not_found_nothing(self, monkeypatch, fast_sleep):
        clock = iter(range(0, 10_000, 1))
        monkeypatch.setattr(ig.time, "monotonic", lambda: next(clock))
        tab = _FakeTab("cyfirma", payload=None)
        assert await _disc(tab)._type_in_search_box("cyfirma") is None

    @pytest.mark.asyncio
    async def test_an_answer_for_another_word_is_ignored(self, monkeypatch, fast_sleep):
        clock = iter(range(0, 10_000, 1))
        monkeypatch.setattr(ig.time, "monotonic", lambda: next(clock))
        tab = _FakeTab("cyfirma", _box_payload("other"), answer_for="cyfirm")
        assert await _disc(tab)._type_in_search_box("cyfirma") is None

    @pytest.mark.asyncio
    async def test_failures_never_raise_and_three_in_a_row_stop_the_typing(self, fast_sleep):
        tab = _FakeTab("x", fail=True)
        d = _disc(tab)
        for _ in range(3):
            assert await d._type_in_search_box("x") is None
        assert tab.box.click.await_count == 3
        assert await d._type_in_search_box("x") is None
        assert tab.box.click.await_count == 3      # not tried a fourth time

    @pytest.mark.asyncio
    async def test_the_setting_turns_it_off(self, monkeypatch, fast_sleep):
        from backend.config.settings import settings
        monkeypatch.setattr(settings, "instagram_search_box_typing", False)
        tab = _FakeTab("x", _box_payload("a"))
        assert await _disc(tab)._type_in_search_box("x") is None
        assert tab.typed == ""


class TestSearchTabUsesTheBrowserRewrite:
    def _ctx(self, owner):
        page = MagicMock()
        page.goto = AsyncMock()
        page.route = AsyncMock()
        page.wait_for_timeout = AsyncMock()
        page.url = "https://www.instagram.com/"
        ctx = MagicMock()
        ctx.new_page = AsyncMock(return_value=page)
        ctx.cookies = AsyncMock(return_value=[{"name": "ds_user_id", "value": "1",
                                               "domain": ".instagram.com"}])
        ctx._bi_session = owner
        return ctx, page

    @pytest.mark.asyncio
    async def test_native_rewrite_means_no_route_on_the_tab(self, fast_sleep):
        owner = SimpleNamespace(rewrite_requests=AsyncMock(return_value=True))
        ctx, page = self._ctx(owner)
        d = Discovery(SimpleNamespace(max_pages=1, max_results=0, timeout=5), ctx)
        await d._search_tab()
        owner.rewrite_requests.assert_awaited_once()
        assert owner.rewrite_requests.await_args.args[0] == APP_UA_PATHS
        page.route.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_it_the_route_is_still_installed(self, fast_sleep):
        owner = SimpleNamespace(rewrite_requests=AsyncMock(return_value=False))
        ctx, page = self._ctx(owner)
        d = Discovery(SimpleNamespace(max_pages=1, max_results=0, timeout=5), ctx)
        await d._search_tab()
        assert page.route.await_count == len(ig.APP_UA_ROUTES)
