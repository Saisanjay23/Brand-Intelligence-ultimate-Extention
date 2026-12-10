"""Instagram discovery and analysis in the analyst's own Chrome, through the
Brand-Intel extension -- with the deep API search (fbsearch/topsearch_flat)
kept exactly as the main tool runs it.

What is proved here, with no browser:
  * the deep search goes out from an instagram.com tab of that Chrome, and
    ONLY after the extension has been told to give that one URL the app
    User-Agent (and drop client hints) -- the same swap the launched browser
    makes; the rule is lifted when the session stops;
  * an extension too old to swap headers makes the search fail LOUDLY with
    "reload the extension", never send it unchanged or out of the browser;
  * the app identity is chosen from a hash of the account id -- the real id
    and every cookie value stay in Chrome;
  * the search box can be found and clicked, and Ctrl+A reaches the page;
  * analysis in Chrome skips the separate no-login browser and keeps the
    account's visit limits.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from backend.config.settings import settings
from backend.extension.bridge import Bridge, ExtensionError
from backend.extension.page import ExtensionContext, ExtensionRequest
from backend.extension.session import ExtensionSession
from backend.platforms.instagram import discovery_engine as IG
from backend.platforms.scan_options import DiscoveryOptions
from backend.tests.test_chrome_extension import FakeExtension, _fast_sleep

LOGGED_IN = [
    {"name": "sessionid", "value": "set", "domain": ".instagram.com"},
    {"name": "ds_user_id", "value": "h:" + "ab" * 32, "domain": ".instagram.com"},
]


def _flat(*names, has_more=False):
    return json.dumps({
        "list": [{"position": i, "user": {
            "pk": str(100 + i), "id": str(100 + i), "username": n, "full_name": n.title(),
            "is_verified": False, "is_private": False,
            "profile_pic_url": f"https://scontent.cdninstagram.com/{n}.jpg"}}
            for i, n in enumerate(names)],
        "has_more": has_more, "status": "ok"})


class InstagramExtension(FakeExtension):
    """FakeExtension plus the two things Instagram's search needs: the header
    rewrite command, and an in-page fetch() that answers the deep search."""

    def __init__(self, bridge, answers=(), rewrite=True, **kw):
        super().__init__(bridge, cookies=kw.pop("cookies", LOGGED_IN), **kw)
        self.answers = list(answers)
        self.rewrite = rewrite
        self.rules: list = []
        self.rule_history: list = []
        self.fetches: list = []      # (url, headers, rules in force)

    def _evaluate(self, expr):
        if "credentials: 'include'" in expr:
            args = _arg_of(expr)
            self.fetches.append((args[0], args[1], [dict(r) for r in self.rules]))
            body = self.answers.pop(0) if self.answers else _flat()
            return {"status": 200, "text": body}
        return super()._evaluate(expr)

    def _handle(self, msg):
        if msg["cmd"] == "rewriteHeaders":
            if not self.rewrite:
                return self._answer(msg, error="unknown command rewriteHeaders")
            self.rules = list(msg["rules"])
            self.rule_history.append((msg["owner"], list(msg["rules"])))
            return self._answer(msg, {"rules": len(self.rules)})
        return super()._handle(msg)


def _arg_of(expr: str):
    """The JSON argument an _expression() call carries: __f(<json>)."""
    start = expr.index("await __f(") + len("await __f(")
    end = expr.index(") : await __f")
    return json.loads(expr[start:end])


def _opts(**kw):
    base = dict(settle=0.5, page_wait=0.3, patience=4, timeout=5, max_seconds=60)
    base.update(kw)
    return DiscoveryOptions(**base)


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    # The typing step polls on the wall clock; it has its own test below.
    monkeypatch.setattr(settings, "instagram_search_box_typing", False, raising=False)


async def _connected(**kw):
    b = Bridge()
    ext = InstagramExtension(b, **kw)
    await ext.connect()
    return b, ext


class TestDeepSearchInYourChrome:
    @pytest.mark.asyncio
    async def test_found_through_the_tab_with_the_app_identity(self, fast):
        b, ext = await _connected(answers=[_flat("cyfirma", "cyfirma_jp", "cyfirmaresearch")])
        session = await ExtensionSession(_opts(), "instagram", bridge=b).start()
        sweep = await IG.Discovery(_opts(), session.ctx).sweep("cyfirma")
        assert sweep.stopped in ("exhausted", "no-new-results", "end"), (sweep.stopped, sweep.error)
        assert len(sweep.hits) == 3
        url, headers, rules = ext.fetches[0]
        assert url.startswith("/api/v1/fbsearch/topsearch_flat/?query=cyfirma")
        # The page's fetch never carries a User-Agent of its own (fetch cannot
        # set one); the extension's rule puts the app's in.
        assert "User-Agent" not in headers and headers["x-ig-app-id"] == "936619743392459"
        assert rules, "the search was sent before the header swap was in place"
        rule = rules[0]
        assert "/api/v1/fbsearch/topsearch_flat/" in rule["parts"]
        assert rule["set"]["User-Agent"].startswith("Instagram ")
        assert rule["dropPrefixes"] == ["sec-ch-ua"]
        await session.stop()
        assert ext.rule_history[-1] == ("instagram", [])   # lifted on stop

    @pytest.mark.asyncio
    async def test_same_account_same_phone(self, fast):
        b, ext = await _connected()
        session = await ExtensionSession(_opts(), "instagram", bridge=b).start()
        ua = await IG.Discovery(_opts(), session.ctx)._app_ua()
        assert ua == IG.app_ua_for("h:" + "ab" * 32) and ua != IG.MOBILE_UA

    @pytest.mark.asyncio
    async def test_old_extension_fails_loudly_never_sends_unchanged(self, fast):
        b, ext = await _connected(rewrite=False)
        session = await ExtensionSession(_opts(), "instagram", bridge=b).start()
        disc = IG.Discovery(_opts(), session.ctx)
        with pytest.raises(ExtensionError, match="click Reload on Brand-Intel"):
            await disc._get(IG.MOBILE_SEARCH_API.format(q="cyfirma", count=30),
                            {"x-ig-app-id": "936619743392459"})
        assert ext.fetches == []

    @pytest.mark.asyncio
    async def test_logged_out_chrome_refuses_before_searching(self, fast):
        b, ext = await _connected(cookies=[])
        from backend.extension.session import NotLoggedIn
        with pytest.raises(NotLoggedIn, match="not logged in to Instagram"):
            await ExtensionSession(_opts(), "instagram", bridge=b).start()
        assert ext.fetches == []


class TestSearchBoxPieces:
    def test_request_headers_are_lower_cased_like_playwright(self):
        r = ExtensionRequest({"requestHeaders": {"X-FB-Friendly-Name": "PolarisSearchBoxRefetchableQuery"}})
        assert r.headers.get("x-fb-friendly-name") == "PolarisSearchBoxRefetchableQuery"

    @pytest.mark.asyncio
    async def test_locator_clicks_the_middle_of_what_it_finds(self, fast):
        b = Bridge()
        ext = InstagramExtension(b)
        boxes = [{"x": 10, "y": 20, "width": 200, "height": 40, "visible": True}]
        orig = ext._evaluate
        ext._evaluate = lambda e: boxes if "placeholder" in e and "querySelectorAll" in e else orig(e)
        clicks = []
        orig_handle = ext._handle

        def handle(msg):
            if msg["cmd"] == "mouse" and msg["type"] == "mousePressed":
                clicks.append((msg["x"], msg["y"]))
            return orig_handle(msg)
        ext._handle = handle
        await ext.connect()
        page = await ExtensionContext("instagram", b).new_page()
        box = page.get_by_placeholder("Search").first
        assert await box.is_visible()
        await box.click(timeout=1000, force=True)
        # the middle, give or take the few pixels a hand lands off
        assert len(clicks) == 1
        (cx, cy), = clicks
        assert abs(cx - 110) <= 3 and abs(cy - 40) <= 2, clicks

    @pytest.mark.asyncio
    async def test_shortcuts_reach_the_extension_whole(self, fast):
        b = Bridge()
        ext = InstagramExtension(b)
        keys = []
        orig_handle = ext._handle

        def handle(msg):
            if msg["cmd"] == "key":
                keys.append(msg.get("key"))
                return ext._answer(msg, {})
            return orig_handle(msg)
        ext._handle = handle
        await ext.connect()
        page = await ExtensionContext("instagram", b).new_page()
        await page.keyboard.press("Control+A")
        assert keys == ["Control+A"]


class _FakeIGScraper:
    def __init__(self, options, cookies, session_id="", anonymous=False):
        assert not anonymous, "the separate no-login browser was started"
        self.session = object()

    async def start(self):
        pass

    async def stop(self):
        pass

    async def pause(self, mult=1.0):
        pass

    async def one(self, url, target, feed, known=None):
        from backend.shared.models.row import Row
        return Row(url=url, target=target, status="OK", profile_name="Someone")


class _FakeIGPlatform:
    def scraper(self):
        return _FakeIGScraper


@pytest.fixture
def ig_in_chrome(monkeypatch):
    from backend.analysis import runner as R
    from backend.tests.test_chrome_extension_analysis import _Connected
    monkeypatch.setattr(settings, "browser_extension_platforms", "twitter,facebook,instagram")
    monkeypatch.setattr(settings, "instagram_analysis_no_login", True, raising=False)
    touched: list[str] = []

    async def _claim(*a, **k):
        touched.append("claim")
        raise AssertionError("a pooled account was claimed")

    async def _rest(*a, **k):
        touched.append("rest")

    async def _no_save(*a, **kw):
        return None

    async def _no_login_phase(*a, **k):
        touched.append("no-login")
        return 0

    monkeypatch.setattr(R.sessions_engine, "session_for_job", _claim)
    monkeypatch.setattr(R.sessions_engine, "rest_session_until", _rest)
    monkeypatch.setattr(R.sessions_engine, "release_claim", lambda *a, **k: None)
    monkeypatch.setattr(R.registry, "get", lambda pid: _FakeIGPlatform())
    monkeypatch.setattr(R.results_db, "save", _no_save)
    monkeypatch.setattr(R.AnalysisRunner, "_no_login_phase", _no_login_phase)
    monkeypatch.setattr(R, "extension_bridge", _Connected())
    monkeypatch.setitem(R._PLATFORM_CONCURRENCY, "instagram", 1)
    monkeypatch.setitem(R._PLATFORM_INTER_BATCH_DELAY, "instagram", 0.0)
    return touched


def _ig_job(urls):
    from backend.analysis import runner as R
    items = [R.AnalysisItem(id=f"i{n}", raw_url=u, url=u, platform="instagram", entity_id=f"e{n}")
             for n, u in enumerate(urls)]
    job = R.AnalysisJob(id="job1", items=items, total=len(items), target_name="Acme")
    job.platform_progress["instagram"] = {"status": "pending", "total": len(items),
                                          "completed": 0, "display_name": "Instagram"}
    return job, items


class TestAnalysisInYourChrome:
    @pytest.mark.asyncio
    async def test_read_in_chrome_without_the_no_login_browser(self, monkeypatch, ig_in_chrome):
        from backend.analysis import runner as R
        from backend.shared import account_budget
        counted = []

        async def hold(platform_id, item, kind, should_stop, log=None, label=""):
            counted.append(account_budget._budget_account(platform_id, item))
            return True

        monkeypatch.setattr(account_budget, "hold", hold)
        job, items = _ig_job([f"https://www.instagram.com/a{n}/" for n in range(2)])
        await R.AnalysisRunner()._scrape_platform(job, "instagram", items)
        assert [it.status for it in items] == ["done", "done"], [it.error for it in items]
        assert ig_in_chrome == []                    # no pool, no no-login phase
        # every visit counted against the Chrome account's own limits
        # Instagram and Threads are one Meta login in that Chrome: one count
        assert counted == ["meta:chrome-extension"] * 2

    @pytest.mark.asyncio
    async def test_daily_limit_stops_and_keeps_the_rest_owed(self, monkeypatch, ig_in_chrome):
        from backend.analysis import runner as R
        from backend.shared import account_budget

        async def hold(platform_id, item, kind, should_stop, log=None, label=""):
            raise account_budget.DailyLimitReached(platform_id, kind, 150, 150)

        monkeypatch.setattr(account_budget, "hold", hold)
        job, items = _ig_job(["https://www.instagram.com/a0/", "https://www.instagram.com/a1/"])
        await R.AnalysisRunner()._scrape_platform(job, "instagram", items)
        assert all(it.status == "error" for it in items)
        assert all("daily profile-visit limit" in it.error for it in items), [it.error for it in items]
        assert ig_in_chrome == []                    # nothing rested in the pool
