"""An account the platform logged out is caught when its browser opens (2026-12-09).

Facebook logged the pooled account out between two runs. The stored jar still
had `c_user`/`xs`; the browser dropped them on its first page load; the login
probe was skipped ("proven healthy 65m ago"); every search then ran logged
out, ended `stalled` with nothing after ~100 s, and was retried on the same
account, which stayed "ready". Now the jar is read right after start (no
request): a missing login cookie retires the account as expired, its keywords
go to another account or stay owed, and the message says what to do.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from backend.discovery import runner as R
from backend.sessions import manager as sm
from backend.shared import resilience
from backend.tests.test_keyword_coverage import _job, _session, _sweep, _wire


def _ctx(jar):
    class Ctx:
        cookies = AsyncMock(return_value=jar)
    return Ctx()


_FB_IN = [{"name": "c_user", "value": "1", "domain": ".facebook.com", "path": "/"},
          {"name": "xs", "value": "x", "domain": ".facebook.com", "path": "/"},
          {"name": "datr", "value": "d", "domain": ".facebook.com", "path": "/"}]
_FB_OUT = [c for c in _FB_IN if c["name"] == "datr"]


class TestMissingLoginCookies:
    @pytest.mark.asyncio
    async def test_logged_in_jar_misses_nothing(self):
        assert await sm.missing_login_cookies("facebook", _ctx(_FB_IN)) == []

    @pytest.mark.asyncio
    async def test_logged_out_jar_names_the_missing_cookies(self):
        assert await sm.missing_login_cookies("facebook", _ctx(_FB_OUT)) == ["c_user", "xs"]

    @pytest.mark.asyncio
    async def test_an_emptied_cookie_counts_as_missing(self):
        jar = [dict(c, value="") if c["name"] == "xs" else c for c in _FB_IN]
        assert await sm.missing_login_cookies("facebook", _ctx(jar)) == ["xs"]

    @pytest.mark.asyncio
    async def test_another_sites_cookie_does_not_count(self):
        jar = _FB_OUT + [{"name": "c_user", "value": "1", "domain": ".example.com", "path": "/"},
                         {"name": "xs", "value": "x", "domain": ".example.com", "path": "/"}]
        assert await sm.missing_login_cookies("facebook", _ctx(jar)) == ["c_user", "xs"]

    @pytest.mark.asyncio
    async def test_x_login_spans_both_hosts(self):
        jar = [{"name": "auth_token", "value": "a", "domain": ".x.com", "path": "/"},
               {"name": "ct0", "value": "c", "domain": ".x.com", "path": "/"}]
        assert await sm.missing_login_cookies("twitter", _ctx(jar)) == []

    @pytest.mark.asyncio
    async def test_unreadable_jar_or_no_browser_is_not_called_logged_out(self):
        class Broken:
            cookies = AsyncMock(side_effect=RuntimeError("browser gone"))
        assert await sm.missing_login_cookies("facebook", Broken()) == []
        assert await sm.missing_login_cookies("facebook", None) == []

    @pytest.mark.asyncio
    async def test_platforms_without_a_login_cookie_never_fail_it(self):
        assert await sm.missing_login_cookies("youtube", _ctx([])) == []
        assert await sm.missing_login_cookies("telegram", _ctx([])) == []


def _logged_out(monkeypatch, dead: set[str]):
    async def _missing(platform_id, ctx):
        sid = str(ctx or "").removeprefix("ctx-")
        return ["c_user", "xs"] if sid in dead else []
    monkeypatch.setattr(R.sessions_engine, "missing_login_cookies", _missing)


class TestTheRunner:
    @pytest.mark.asyncio
    async def test_the_logged_out_account_is_retired_and_another_takes_over(self, monkeypatch):
        ledger = _wire(monkeypatch, "facebook", [_session("a"), _session("b")])
        marked: list[tuple[str, str, str]] = []
        original = R.sessions_engine.mark_session_failed

        async def _mark(platform_id, session_id, reason="expired", detail="", **kw):
            marked.append((session_id, reason, detail))
            await original(platform_id, session_id, reason, detail)

        monkeypatch.setattr(R.sessions_engine, "mark_session_failed", _mark)
        _logged_out(monkeypatch, {"a"})

        job = _job(["kw0", "kw1"], "facebook", ["people"])
        prog = await _sweep(job, "facebook")

        assert [m[:2] for m in marked] == [("a", "expired")]
        assert "c_user" in marked[0][2]
        for kw in ("kw0", "kw1"):
            assert ledger.state[ledger._key("facebook", "people", "individual", kw)][0] \
                == resilience.SATISFIED
        assert prog.status == "done"

    @pytest.mark.asyncio
    async def test_the_only_account_logged_out_owes_every_keyword_and_says_why(self, monkeypatch):
        ledger = _wire(monkeypatch, "facebook", [_session("a")])
        _logged_out(monkeypatch, {"a"})

        job = _job(["kw0", "kw1"], "facebook", ["people"])
        prog = await _sweep(job, "facebook")

        assert prog.status == "failed"
        assert "logged out" in prog.note and "fresh cookies" in prog.note
        for kw in ("kw0", "kw1"):
            state = ledger.state.get(ledger._key("facebook", "people", "individual", kw))
            assert state is None or state[0] != resilience.SATISFIED


# ------------------------------------------- X: suggestions are not results (2026-12-09)

class TestXSuggestionsAreNotResults:
    def test_no_results_page_with_suggestion_cards_saves_nobody(self, monkeypatch):
        """Live: a made-up keyword came back with TechnoFino, asktarunn and
        nytimes -- X's "Who to follow" cards, read by the DOM fallback."""
        from backend.tests.test_discovery_robustness_2026_09_29 import _XPage, _x_sweep

        class Page(_XPage):
            async def evaluate(self, script, *_a, **_kw):
                if "UserCell" in str(script):
                    return [{"handle": "nytimes", "name": "The New York Times",
                             "avatar": "", "verified": True}]
                return []

        page = Page("https://x.com/search?q=zqx", 'No results for "zqx"')
        out = _x_sweep(monkeypatch, page, keyword="zqx")
        assert (out.stopped, out.complete) == ("no-results", True)
        assert out.hits == [] and out.users == []

    def test_the_dom_fallback_reads_only_the_results_column(self):
        from backend.platforms.twitter.discovery_engine import JS_DOM_USERS
        assert 'primaryColumn' in JS_DOM_USERS
        assert 'sidebarColumn' in JS_DOM_USERS and "aside" in JS_DOM_USERS


# ------------------------------- a recovered account failure leaves no warning (2026-12-09)

def _rate_limited_on(monkeypatch, dead: set[str]):
    from backend.shared.models.row import Row
    from backend.tests.test_keyword_coverage import FakeSweep

    class Disc:
        def __init__(self, options, ctx, anonymous: bool = False):
            self.sid = str(ctx or "").removeprefix("ctx-")

        async def sweep(self, keyword, tab):
            if self.sid in dead:
                return FakeSweep(hits=[], complete=False, stopped="rate_limited",
                                 error="rate_limited: x search page shows a rate-limit notice")
            return FakeSweep(hits=[Row(url=f"https://x.com/{keyword}", target=keyword,
                                       original_feed="", status="OK", profile_name=keyword)])

    plat = R.sessions_engine.session_for_job.__self__.plat
    monkeypatch.setattr(plat, "discoverer", lambda: Disc)


class TestARecoveredAccountFailure:
    @pytest.mark.asyncio
    async def test_another_account_finishing_it_leaves_the_platform_done(self, monkeypatch):
        ledger = _wire(monkeypatch, "twitter", [_session("a"), _session("b")])
        _rate_limited_on(monkeypatch, {"a"})
        prog = await _sweep(_job(["cyfirma"], "twitter", ["people"]), "twitter")
        assert prog.status == "done" and prog.note == ""
        assert ledger.state[ledger._key("twitter", "people", "individual", "cyfirma")][0] \
            == resilience.SATISFIED

    @pytest.mark.asyncio
    async def test_no_account_finishing_it_is_never_done(self, monkeypatch):
        ledger = _wire(monkeypatch, "twitter", [_session("a")])
        _rate_limited_on(monkeypatch, {"a"})
        prog = await _sweep(_job(["cyfirma"], "twitter", ["people"]), "twitter")
        assert prog.status != "done" and prog.note
        state = ledger.state.get(ledger._key("twitter", "people", "individual", "cyfirma"))
        assert state is None or state[0] != resilience.SATISFIED

    @pytest.mark.asyncio
    async def test_no_account_left_still_names_why(self, monkeypatch):
        _wire(monkeypatch, "twitter", [_session("a")])
        _rate_limited_on(monkeypatch, {"a"})
        prog = await _sweep(_job(["cyfirma", "kw2"], "twitter", ["people"]), "twitter")
        assert "rate-limit notice" in prog.note
