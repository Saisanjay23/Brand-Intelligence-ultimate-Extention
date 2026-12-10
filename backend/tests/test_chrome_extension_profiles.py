"""Several Chrome profiles, one worker each.

Each Chrome profile with the Brand-Intel extension installed is its own set
of logins, so each connects under its own name and becomes one more worker:
discovery splits keywords across them and analysis splits profiles, the way
the main tool spreads work across pooled accounts. What is proved here, with
no browser:
  * two profiles connect side by side; the same name again replaces itself;
  * a Chrome that is refused hands its work to the others, and only the LAST
    one standing stops the platform;
  * analysis runs on every connected Chrome, each with its own visit count,
    and finishes the batch when one of them is stopped.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from backend.analysis import runner as R
from backend.discovery import runner as DR
from backend.extension.bridge import (Bridge, BridgeHub, ExtensionDisconnected,
                                      chrome_hand_over)
from backend.shared import account_budget
from backend.shared.models.row import Row
from backend.tests.test_chrome_extension_analysis import (PLATFORM, _FakePlatform,  # noqa: F401
                                                         _FakeScraper, _job, in_chrome)


async def _plug(hub: BridgeHub, name: str):
    """A Chrome saying hello under `name`; returns (its Bridge, sent frames)."""
    sent: list[dict] = []

    async def send(text):
        sent.append(json.loads(text))

    async def close():
        pass

    chrome, _ = await hub.attach(send, close, {"version": "0.3.0", "name": name})
    return chrome, sent


class TestSeveralChromesConnect:
    @pytest.mark.asyncio
    async def test_two_profiles_connect_side_by_side(self):
        hub = BridgeHub()
        await _plug(hub, "Profile B")
        await _plug(hub, "Profile A")
        assert [c.name for c in hub.chromes()] == ["Profile A", "Profile B"]
        status = hub.status()
        assert status["connected"] and len(status["chromes"]) == 2

    @pytest.mark.asyncio
    async def test_the_same_name_again_replaces_only_itself(self):
        hub = BridgeHub()
        a1, _ = await _plug(hub, "A")
        await _plug(hub, "B")
        waiting = asyncio.ensure_future(a1.call("newTab", timeout=5))
        await asyncio.sleep(0)
        a2, _ = await _plug(hub, "A")          # profile A reloaded its extension
        with pytest.raises(ExtensionDisconnected):
            await waiting
        assert a2 is a1 and a1.connected
        assert [c.name for c in hub.chromes()] == ["A", "B"]

    @pytest.mark.asyncio
    async def test_an_unnamed_chrome_is_called_chrome(self):
        hub = BridgeHub()
        chrome, _ = await _plug(hub, "")
        assert chrome.name == "Chrome"

    def test_asking_for_a_chrome_that_is_not_there_is_loud_not_none(self):
        missing = BridgeHub().get("Profile Z")
        assert not missing.connected


class TestHandOver:
    def test_only_the_last_chrome_standing_stops_the_platform(self):
        peers = {"alive": 3}
        a, b, c = ({"chrome": n, "peers": peers} for n in "abc")
        assert chrome_hand_over(a) is True       # b and c carry on
        assert chrome_hand_over(a) is True       # counted once, not twice
        assert chrome_hand_over(b) is True       # c carries on
        assert chrome_hand_over(c) is False      # nobody left
        assert peers["alive"] == 0

    def test_a_lone_chrome_never_hands_over(self):
        assert chrome_hand_over({"chrome": "", "peers": {"alive": 1}}) is False
        assert chrome_hand_over({"chrome": ""}) is False

    @pytest.mark.asyncio
    async def test_discovery_gets_one_worker_per_chrome(self, monkeypatch):
        hub = BridgeHub()
        await _plug(hub, "A")
        await _plug(hub, "B")
        monkeypatch.setattr(DR, "extension_bridge", hub)
        items = DR._chrome_items()
        assert [i["chrome"] for i in items] == ["A", "B"]
        assert items[0]["peers"] is items[1]["peers"] and items[0]["peers"]["alive"] == 2
        assert "'A'" in items[0]["identifier"]


# ------------------------------------------------------- analysis, two Chromes

class _TwoChromes:
    """Two connected Chromes, by name."""
    connected = True

    def __init__(self, names=("A", "B")):
        self._b = {n: Bridge(n) for n in names}

    async def wait_connected(self, timeout=None):
        return True

    def chromes(self):
        return list(self._b.values())

    def get(self, name=""):
        return self._b[name]


class _ChromeScraper(_FakeScraper):
    """Records which Chrome read each URL; `refuse` names a Chrome whose
    login is stopped on its first profile."""
    reads: list[tuple[str, str]] = []
    refuse = ""

    async def one(self, url, target, feed, known=None):
        chrome = self.session.bridge.name
        if chrome == self.refuse:
            raise RuntimeError("checkpoint detected")
        _ChromeScraper.reads.append((chrome, url))
        await asyncio.sleep(0)
        return Row(url=url, target=target, status="OK", profile_name="Someone")


class _ChromePlatform:
    def scraper(self):
        return _ChromeScraper


@pytest.fixture
def two_chromes(monkeypatch, in_chrome):
    monkeypatch.setattr(R, "extension_bridge", _TwoChromes())
    monkeypatch.setattr(R.registry, "get", lambda pid: _ChromePlatform())
    keys: list[str] = []

    async def _hold(platform_id, item, *a, **k):
        keys.append(item.get("budget_key", ""))
        return True

    monkeypatch.setattr(account_budget, "hold", _hold)
    _ChromeScraper.reads = []
    _ChromeScraper.refuse = ""
    return keys


class TestAnalysisOnSeveralChromes:
    @pytest.mark.asyncio
    async def test_both_chromes_read_with_their_own_counts(self, two_chromes, in_chrome):
        job, items = _job([f"https://x.com/a{n}" for n in range(6)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert [it.status for it in items] == ["done"] * 6, [it.error for it in items]
        assert {c for c, _ in _ChromeScraper.reads} == {"A", "B"}
        assert {"twitter:chrome-extension:A", "twitter:chrome-extension:B"} <= set(two_chromes)
        assert in_chrome == []                  # the pool was never touched

    @pytest.mark.asyncio
    async def test_one_chrome_stopped_the_other_finishes_the_batch(self, two_chromes, in_chrome):
        _ChromeScraper.refuse = "A"
        job, items = _job([f"https://x.com/a{n}" for n in range(5)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert [it.status for it in items] == ["done"] * 5, [it.error for it in items]
        assert {c for c, _ in _ChromeScraper.reads} == {"B"}

    @pytest.mark.asyncio
    async def test_both_stopped_names_the_last_one(self, monkeypatch, two_chromes, in_chrome):
        class _Both(_ChromeScraper):
            async def one(self, url, target, feed, known=None):
                raise RuntimeError("checkpoint detected")

        monkeypatch.setattr(R.registry, "get", lambda pid: type("P", (), {"scraper": lambda s: _Both})())
        job, items = _job([f"https://x.com/a{n}" for n in range(3)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert all(it.status == "error" for it in items)
        assert any("login was stopped" in it.error for it in items), [it.error for it in items]


class TestAStoppedChromeIsNotAskedAgain:
    @pytest.mark.asyncio
    async def test_the_next_round_goes_only_to_chromes_still_in(self, monkeypatch):
        # Live 2026-12-10: Chrome 'Chrome' hit an X checkpoint and handed its
        # keyword back after 'Chrome-muqx' had already finished, so nobody
        # took it. The next round must offer it to 'Chrome-muqx' -- and
        # never to the stopped one.
        hub = BridgeHub()
        await _plug(hub, "Chrome")
        await _plug(hub, "Chrome-muqx")
        monkeypatch.setattr(DR, "extension_bridge", hub)
        peers: dict = {}
        first = DR._chrome_items(peers)
        assert [i["chrome"] for i in first] == ["Chrome", "Chrome-muqx"]
        assert chrome_hand_over(first[0]) is True          # 'Chrome' stopped
        second = DR._chrome_items(peers)
        assert [i["chrome"] for i in second] == ["Chrome-muqx"]
        assert chrome_hand_over(second[0]) is False        # the last one
        assert DR._chrome_items(peers) == []

    @pytest.mark.asyncio
    async def test_analysis_rounds_skip_the_stopped_chrome(self, monkeypatch):
        hub = BridgeHub()
        await _plug(hub, "A")
        await _plug(hub, "B")
        monkeypatch.setattr(R, "extension_bridge", hub)
        peers: dict = {}
        a, _b = R._chrome_items(peers)
        chrome_hand_over(a)
        assert [i["chrome"] for i in R._chrome_items(peers)] == ["B"]
