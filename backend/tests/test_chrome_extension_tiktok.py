"""TikTok discovery and analysis in the analyst's own Chrome, through the
Brand-Intel extension.

The TikTok engines run unchanged except in one place. What is proved here,
with no browser:
  * the Users-tab pass of a search stays in that Chrome -- with a pooled
    login it opens a separate, launched no-login browser, which is exactly
    what running in the analyst's Chrome is meant to avoid;
  * a page-load response can be matched to the page's main frame
    (`req.is_navigation_request()` and `req.frame == page.main_frame`), which
    is how TikTok analysis reads a refused profile's HTTP status;
  * Chrome not logged in to tiktok.com refuses before searching, and TikTok
    joins the extension like the others.
"""

from __future__ import annotations

import pytest

from backend.config.settings import settings
from backend.extension import bridge as bridge_mod
from backend.extension.bridge import Bridge
from backend.extension.page import ExtensionContext, ExtensionRequest, ExtensionResponse
from backend.extension.session import ExtensionSession, NotLoggedIn
from backend.platforms.scan_options import DiscoveryOptions
from backend.platforms.tiktok import discovery_engine as TT
from backend.tests.test_chrome_extension import FakeExtension

TIKTOK_LOGIN = [{"name": "sessionid", "value": "set", "domain": ".tiktok.com"}]


def _opts(**kw):
    base = dict(settle=0.5, page_wait=0.3, patience=4, timeout=5, max_seconds=60)
    base.update(kw)
    return DiscoveryOptions(**base)


class TestUsersPassStaysInYourChrome:
    @pytest.mark.asyncio
    async def test_no_separate_browser_is_opened(self, monkeypatch):
        used = {}

        async def search_users(*a, **k):
            raise AssertionError("a separate no-login browser was opened")

        async def search_users_in(ctx, keywords, **k):
            used["ctx"] = ctx
            return {keywords[0]: [TT.TikTokUser(username="cyfirma", nickname="CYFIRMA")]}

        monkeypatch.setattr(TT, "search_users", search_users)
        monkeypatch.setattr(TT, "search_users_in", search_users_in)
        ctx = ExtensionContext("tiktok", Bridge())
        disc = TT.Discovery(_opts(), ctx)
        out = TT.Sweep(keyword="cyfirma", tab="people")
        await disc._merge_user_accounts(out)
        assert used["ctx"] is ctx
        assert [u.username for u in out.users] == ["cyfirma"]

    @pytest.mark.asyncio
    async def test_a_pooled_login_still_uses_the_no_login_browser(self, monkeypatch):
        # The main-tool behaviour is untouched when the context is not the
        # extension's.
        called = []

        async def search_users(keywords, **k):
            called.append("separate")
            return {keywords[0]: []}

        monkeypatch.setattr(TT, "search_users", search_users)
        disc = TT.Discovery(_opts(), object())
        await disc._merge_user_accounts(TT.Sweep(keyword="cyfirma", tab="people"))
        assert called == ["separate"]


class TestMainFrameDocuments:
    def _page(self):
        from backend.extension.page import ExtensionPage
        return ExtensionPage(ExtensionContext("tiktok", Bridge()), 11)

    def test_the_page_load_is_the_main_frames_navigation(self):
        page = self._page()
        r = ExtensionResponse(page, {"url": "https://www.tiktok.com/@x", "status": 403,
                                     "resourceType": "Document", "mainFrame": True})
        assert r.request.is_navigation_request() and r.request.frame == page.main_frame
        assert r.status == 403

    def test_an_iframe_document_is_not(self):
        page = self._page()
        r = ExtensionResponse(page, {"url": "https://ads.example/", "status": 200,
                                     "resourceType": "Document", "mainFrame": False})
        assert r.request.is_navigation_request() and r.request.frame != page.main_frame

    def test_an_xhr_is_not_a_navigation(self):
        r = ExtensionRequest({"resourceType": "XHR"})
        assert not r.is_navigation_request()


class TestTikTokJoinsTheExtension:
    def test_listed_with_the_others(self, monkeypatch):
        monkeypatch.setattr(settings, "browser_extension_platforms",
                            "twitter,facebook,instagram,threads,tiktok")
        assert bridge_mod.uses_extension("tiktok")
        assert not bridge_mod.uses_extension("youtube")

    @pytest.mark.asyncio
    async def test_logged_out_chrome_refuses(self):
        b = Bridge()
        await FakeExtension(b, cookies=[]).connect()
        with pytest.raises(NotLoggedIn, match="not logged in to TikTok"):
            await ExtensionSession(_opts(), "tiktok", bridge=b).start()

    @pytest.mark.asyncio
    async def test_logged_in_chrome_starts(self):
        b = Bridge()
        await FakeExtension(b, cookies=TIKTOK_LOGIN).connect()
        assert await ExtensionSession(_opts(), "tiktok", bridge=b).start()


# ------------------------------------------------ last-post date from the grid

import json as _json

from backend.platforms.scan_options import ScanOptions
from backend.platforms.tiktok import analysis_engine as A
from backend.tests.test_tiktok_end_to_end import _Ctx, _Page

# A profile whose payload carries counts but an EMPTY itemList -- what
# TikTok serves today (live, 2026-12-10, @cyberfirm: 35 videos, itemList []).
_NO_ITEMS = _json.dumps({"__DEFAULT_SCOPE__": {"webapp.user-detail": {"userInfo": {
    "user": {"uniqueId": "cyberfirm", "nickname": "Cyber security", "signature": "x"},
    "stats": {"followerCount": 12700, "followingCount": 441, "videoCount": 35},
    "itemList": [],
}}}})

# Real ids from that profile: pinned (2026-11-05) first, newest (2026-12-10) next.
_GRID = ["7704772675545206036", "7717693557695466773", "7717401441387695380"]


class _GridPage(_Page):
    def __init__(self, grid, **kw):
        super().__init__(**kw)
        self._grid = grid

    async def evaluate(self, js, *args):
        if "video|photo" in js:
            return list(self._grid)
        return await super().evaluate(js, *args)


async def _visit(monkeypatch, grid, search=""):
    page = _GridPage(grid, body="Cyber security\n12.7K Followers\n", hydration=_NO_ITEMS)
    scraper = A.Scraper(ScanOptions(timeout=5, settle=0.05), [], session_id="")
    scraper.session = None
    monkeypatch.setattr(A.Scraper, "ctx", property(lambda self: _Ctx(page)))
    searched = []

    async def _search(_ctx, handle, *a, **k):
        searched.append(handle)
        return search

    monkeypatch.setattr(A, "newest_post_via_search", _search)
    row = await scraper.process("https://www.tiktok.com/@cyberfirm", "Cyfirma", "cyfirma.com")
    return row, searched


class TestLastPostFromTheProfileGrid:
    @pytest.mark.asyncio
    async def test_the_newest_rendered_tile_is_the_last_post(self, monkeypatch):
        row, searched = await _visit(monkeypatch, _GRID)
        assert row.last_post_iso.startswith("2026-12-10"), row.last_post_iso
        assert row.src.get("last_post") == "profile-grid"
        assert row.posts_seen == "yes"
        assert searched == [], "the extra search page ran although the date was on screen"

    @pytest.mark.asyncio
    async def test_no_tiles_falls_back_to_search(self, monkeypatch):
        row, searched = await _visit(monkeypatch, [], search="2025-01-02T00:00:00+00:00")
        assert searched == ["cyberfirm"]
        assert row.last_post_iso.startswith("2025-01-02")
        assert row.src.get("last_post") == A.LAST_POST_LOWER_BOUND

    @pytest.mark.asyncio
    async def test_a_blank_date_always_says_why(self, monkeypatch):
        row, _ = await _visit(monkeypatch, [], search="")
        assert row.last_post_iso == ""
        assert "last-post date unknown" in row.notes
