"""Threads discovery and analysis in the analyst's own Chrome, through the
Brand-Intel extension.

The Threads engines only open pages, scroll with the wheel and read the
rendered page -- all things the extension already does -- so they run
unchanged. What is proved here, with no browser:
  * a Threads search runs end to end in "your Chrome" and files its finds;
  * Chrome not logged in to threads.com refuses before searching;
  * Threads joins the extension like the others (readiness, no pool);
  * Instagram and Threads, being ONE Meta login in that Chrome, share one
    profile-visit count -- as two pooled sessions of one account do.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.config.settings import settings
from backend.extension import bridge as bridge_mod
from backend.extension.bridge import Bridge
from backend.extension.session import ExtensionSession, NotLoggedIn
from backend.platforms.scan_options import DiscoveryOptions
from backend.platforms.threads import discovery_engine as TH
from backend.tests.test_chrome_extension import FakeExtension, _fast_sleep

THREADS_LOGIN = [{"name": "sessionid", "value": "set", "domain": ".threads.com"}]


def _card(handle, name, followers):
    return {"u": handle, "lines": [handle, name, f"{followers} followers"],
            "img": f"https://scontent.cdninstagram.com/{handle}.jpg", "ver": False}


class ThreadsExtension(FakeExtension):
    """Serves the Threads Profiles search: `rounds` are successive snapshots
    of the rendered page (the list grows as it scrolls)."""

    def __init__(self, bridge, rounds=(), **kw):
        super().__init__(bridge, cookies=kw.pop("cookies", THREADS_LOGIN), **kw)
        self.rounds = list(rounds)
        self.url = ""

    def _handle(self, msg):
        if msg["cmd"] == "goto":
            self.url = msg["url"]
        return super()._handle(msg)

    def _evaluate(self, expr):
        if expr is not None and "cards" in expr and "lines" in expr and "dialog" in expr:
            if "search" not in self.url:
                return {"url": self.url, "lines": [], "cards": []}
            cards = self.rounds[0] if len(self.rounds) == 1 else self.rounds.pop(0)
            return {"url": self.url, "lines": ["Search"], "cards": cards, "dialog": ""}
        return super()._evaluate(expr)


def _opts(**kw):
    base = dict(settle=0.5, page_wait=0.3, patience=4, timeout=5, max_seconds=60)
    base.update(kw)
    return DiscoveryOptions(**base)


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(TH, "_page_gap", _no_gap)


async def _no_gap(*_a, **_k):
    return None


class TestThreadsSearchInYourChrome:
    @pytest.mark.asyncio
    async def test_found_through_your_chrome(self, fast):
        b = Bridge()
        first = [_card("cyfirma", "CYFIRMA", 120), _card("cyfirma_jp", "Cyfirma JP", 40)]
        ext = ThreadsExtension(b, rounds=[first, first + [_card("defnce.app", "DeFNCE", 9)]])
        await ext.connect()
        session = await ExtensionSession(_opts(), "threads", bridge=b).start()
        sweep = await TH.Discovery(_opts(), session.ctx).sweep("cyfirma")
        names = sorted(getattr(h, "username", None) or getattr(h, "handle", "") or h.url
                       for h in sweep.hits)
        assert len(sweep.hits) == 3, (sweep.stopped, sweep.error, names)
        assert sweep.stopped in ("exhausted", "cap:platform", "cap:pages", "cap:results"), sweep.stopped
        assert any("threads.com/search?q=cyfirma" in g["url"] for g in ext.gotos)
        await session.stop()

    @pytest.mark.asyncio
    async def test_logged_out_chrome_refuses_before_searching(self, fast):
        b = Bridge()
        ext = ThreadsExtension(b, cookies=[])
        await ext.connect()
        with pytest.raises(NotLoggedIn, match="not logged in to Threads"):
            await ExtensionSession(_opts(), "threads", bridge=b).start()
        assert ext.gotos == []


class TestThreadsJoinsTheExtension:
    def test_listed_with_the_others(self, monkeypatch):
        monkeypatch.setattr(settings, "browser_extension_platforms",
                            "twitter,facebook,instagram,threads")
        assert bridge_mod.uses_extension("threads")
        assert not bridge_mod.uses_extension("tiktok")

    @pytest.mark.asyncio
    async def test_skipped_by_name_when_not_connected(self, monkeypatch):
        from backend.discovery import runner as DR
        monkeypatch.setattr(settings, "browser_extension_platforms", "threads")
        monkeypatch.setattr(DR, "extension_bridge", Bridge())
        ready, skipped = await DR.discovery_runner.platform_readiness(["threads"])
        assert ready == [] and "extension is not connected" in skipped["threads"]


class TestOneMetaLoginOneCount:
    def test_instagram_and_threads_share_the_chromes_count(self):
        from backend.analysis import runner as AR
        from backend.shared import account_budget
        ig = account_budget._budget_account("instagram", AR._chrome_budget_item("instagram"))
        th = account_budget._budget_account("threads", AR._chrome_budget_item("threads"))
        x = account_budget._budget_account("twitter", AR._chrome_budget_item("twitter"))
        assert ig == th == "meta:chrome-extension"
        assert x == "twitter:chrome-extension"


class TestTheExtensionMaySeeEachLogin:
    def test_every_cookie_domain_is_covered_by_a_wildcard_permission(self):
        # Found live 2026-12-10: the manifest allowed only www.threads.com,
        # Threads keeps `sessionid` on .threads.com, and Chrome hides a
        # cookie whose domain the extension has no permission for -- so a
        # logged-in Chrome read as "not logged in to Threads".
        import json
        from pathlib import Path
        from backend.extension.page import COOKIE_DOMAINS
        root = Path(__file__).resolve().parents[2]
        perms = json.loads((root / "chrome-extension" / "manifest.json").read_text())["host_permissions"]
        for platform, domains in COOKIE_DOMAINS.items():
            for d in domains:
                assert f"https://*.{d}/*" in perms, f"{platform}: no permission for .{d} cookies"
