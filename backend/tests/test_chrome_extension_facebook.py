"""Facebook discovery and analysis in the analyst's own Chrome, through the
Brand-Intel extension.

The engines run unchanged on the extension (live-checked 2026-12-10: people
and pages searches, profile and Page analysis with screenshots). What is
proved here, with no browser:
  * Facebook joins the extension the same way X does -- readiness, no pooled
    account, a loud stop when the Chrome cannot be used;
  * a Page whose own posts carry its hashtag resolves to the PAGE, not the
    hashtag. Found live: facebook.com/cyfirma was read off the #cyfirma
    hashtag entity (name "Hashtag", no counts) whenever that came first.
"""

from __future__ import annotations

import json

import pytest

from backend.analysis import runner as AR
from backend.config.settings import settings
from backend.extension import bridge as bridge_mod
from backend.extension.bridge import Bridge
from backend.platforms.facebook.analysis_engine import Harvest, Scraper, _is_profile_root
from backend.tests.test_chrome_extension import FakeExtension
from backend.tests.test_chrome_extension_analysis import (
    _Connected, _Gone, _FakeScraper, _job, in_chrome)  # noqa: F401  (fixture)

PAGE_ID = "100064059965949"
HASHTAG_ID = "1757122637655317"


def _hashtag():
    return json.dumps({"entity": {"__typename": "Hashtag", "__isEntity": "Hashtag",
                                  "url": "https://www.facebook.com/hashtag/cyfirma",
                                  "id": HASHTAG_ID}})


def _page_entity():
    return json.dumps({"user": {"__typename": "User", "id": PAGE_ID,
                                "url": "https://www.facebook.com/Cyfirma", "name": "Cyfirma"}})


class TestAHashtagIsNotThePage:
    def test_the_page_wins_even_when_the_hashtag_comes_first(self):
        h = Harvest()
        h.add_embedded([_hashtag(), _page_entity()])
        assert Scraper.entity_id_for(h, "https://www.facebook.com/cyfirma") == PAGE_ID

    def test_a_hashtag_alone_resolves_nothing(self):
        h = Harvest()
        h.add_embedded([_hashtag()])
        assert Scraper.entity_id_for(h, "https://www.facebook.com/cyfirma") == ""

    @pytest.mark.parametrize("url,ok", [
        ("https://www.facebook.com/cyfirma", True),
        ("https://www.facebook.com/Cyfirma/", True),
        ("https://m.facebook.com/cyfirma?ref=x", True),
        ("https://www.facebook.com/hashtag/cyfirma", False),
        ("https://www.facebook.com/groups/cyfirma", False),
        ("https://www.facebook.com/events/cyfirma", False),
        ("https://www.facebook.com/somebody/cyfirma", False),
    ])
    def test_only_the_profile_root_counts(self, url, ok):
        assert _is_profile_root(url, "cyfirma") is ok


class TestFacebookJoinsTheExtension:
    def test_it_is_listed_beside_x(self, monkeypatch):
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter,facebook")
        assert bridge_mod.uses_extension("facebook") and bridge_mod.uses_extension("twitter")
        assert not bridge_mod.uses_extension("instagram")

    @pytest.mark.asyncio
    async def test_discovery_skips_it_by_name_when_not_connected(self, monkeypatch):
        from backend.discovery import runner as DR
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter,facebook")
        monkeypatch.setattr(DR, "extension_bridge", Bridge())
        ready, skipped = await DR.discovery_runner.platform_readiness(["facebook"])
        assert ready == [] and "extension is not connected" in skipped["facebook"]

    @pytest.mark.asyncio
    async def test_discovery_ready_when_connected(self, monkeypatch):
        from backend.discovery import runner as DR
        b = Bridge()
        await FakeExtension(b).connect()
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter,facebook")
        monkeypatch.setattr(DR, "extension_bridge", b)
        ready, skipped = await DR.discovery_runner.platform_readiness(["facebook"])
        assert ready == ["facebook"] and not skipped


def _fb_job(urls):
    job, items = _job(urls)
    for it in items:
        it.platform = "facebook"
    job.platform_progress = {"facebook": job.platform_progress["twitter"]}
    return job, items


class TestFacebookAnalysisUsesTheChrome:
    @pytest.mark.asyncio
    async def test_read_with_no_pooled_account(self, monkeypatch, in_chrome):
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter,facebook")
        monkeypatch.setattr(AR, "extension_bridge", _Connected())
        monkeypatch.setitem(AR._PLATFORM_CONCURRENCY, "facebook", 1)
        monkeypatch.setitem(AR._PLATFORM_INTER_BATCH_DELAY, "facebook", 0.0)
        job, items = _fb_job([f"https://www.facebook.com/p{n}" for n in range(2)])
        await AR.AnalysisRunner()._scrape_platform(job, "facebook", items)
        assert [it.status for it in items] == ["done", "done"], [it.error for it in items]
        assert in_chrome == []

    @pytest.mark.asyncio
    async def test_not_connected_says_so(self, monkeypatch, in_chrome):
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter,facebook")
        monkeypatch.setattr(AR, "extension_bridge", _Gone())
        job, items = _fb_job(["https://www.facebook.com/p0"])
        await AR.AnalysisRunner()._scrape_platform(job, "facebook", items)
        assert items[0].status == "error"
        assert "Facebook is set to run in your Chrome" in items[0].error
        assert in_chrome == []
