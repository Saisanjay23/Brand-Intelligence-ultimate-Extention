"""Instagram discovery when the account has been logged out (2026-12-09).

What happened live: the account passed its login check, then the first search
answered HTTP 404, the web fallback 404 too, and the browser came back without
its `sessionid` cookie. The sweep filed a plain `http-404`, the account stayed
"ready", the keyword was retried on the same dead login, and nothing said
"this account needs new cookies".

Now a failed, empty search on a browser with no `sessionid`:
  * ends `logged-out`, BROKEN -- the keyword stays owed, never "searched";
  * carries an error the runner reads as "expired", so the account leaves
    rotation and the keyword goes to another account;
  * does NOT fire the web fallback (it would "cover" the keyword with the
    handful of accounts a logged-out browser gets).
A failed search whose browser still holds the login keeps the old path.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.platforms.instagram import discovery_engine as IG
from backend.shared import resilience
from backend.shared.models.row import Row
from backend.tests.test_keyword_coverage import (FakeSweep, _job, _session, _sweep,
                                                 _wire)


def _resp(status: int, body: str = ""):
    r = MagicMock()
    r.status = status
    r.text = AsyncMock(return_value=body)
    return r


def _disc(responses, jar):
    ctx = MagicMock()
    ctx.new_page = AsyncMock(side_effect=RuntimeError("no browser in tests"))
    ctx.request.get = AsyncMock(side_effect=responses)
    ctx.cookies = AsyncMock(return_value=jar)
    disc = IG.Discovery(SimpleNamespace(max_pages=0, max_results=0, timeout=5), ctx,
                        vendor=False)
    return disc, ctx


_NO_LOGIN = [{"name": "csrftoken", "value": "x"}, {"name": "mid", "value": "y"}]
_LOGGED_IN = _NO_LOGIN + [{"name": "sessionid", "value": "abc"}]


class TestEngine:
    @pytest.mark.asyncio
    async def test_404_and_no_sessionid_is_logged_out(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        disc, ctx = _disc([_resp(404, "<html>not found</html>")] * 2, _NO_LOGIN)

        sweep = await disc.sweep("cyfirma")

        assert sweep.stopped == "logged-out" and not sweep.complete and not sweep.hits
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) == resilience.BROKEN
        assert resilience.classify_failure(sweep.error) == "expired"
        # both search endpoints asked, then no web fallback request
        assert ctx.request.get.await_count == len(IG.SEARCH_ENDPOINTS)

    @pytest.mark.asyncio
    async def test_404_while_still_logged_in_keeps_the_old_path(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        disc, ctx = _disc([_resp(404)] * 3, _LOGGED_IN)

        sweep = await disc.sweep("cyfirma")

        assert sweep.stopped == "http-404"
        assert resilience.classify_failure(sweep.error or sweep.stopped) is None
        assert ctx.request.get.await_count == 3          # web fallback was tried

    @pytest.mark.asyncio
    async def test_an_empty_sessionid_counts_as_logged_out(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        jar = _NO_LOGIN + [{"name": "sessionid", "value": ""}]
        disc, _ = _disc([_resp(404)] * 2, jar)
        assert (await disc.sweep("cyfirma")).stopped == "logged-out"

    @pytest.mark.asyncio
    async def test_an_unreadable_jar_is_not_called_logged_out(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        disc, ctx = _disc([_resp(404)] * 3, _NO_LOGIN)
        ctx.cookies = AsyncMock(side_effect=RuntimeError("browser gone"))
        sweep = await disc.sweep("cyfirma")
        assert sweep.stopped == "http-404"
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) == resilience.BROKEN

    @pytest.mark.asyncio
    async def test_a_genuine_empty_result_is_never_called_logged_out(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        body = json.dumps({"status": "ok", "users": [], "has_more": False})
        disc, ctx = _disc([_resp(200, body)], _NO_LOGIN)
        sweep = await disc.sweep("cyfirma")
        # a confirmed empty search is a real answer, logged-in check or not
        assert sweep.stopped == "exhausted" and sweep.complete

    @pytest.mark.asyncio
    async def test_results_found_is_never_called_logged_out(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        users = [{"username": "cyfirma", "pk": "1", "profile_pic_url": "https://c/a.jpg"}]
        body = json.dumps({"status": "ok", "users": users, "has_more": False})
        disc, ctx = _disc([_resp(200, body)], _NO_LOGIN)
        sweep = await disc.sweep("cyfirma")
        assert len(sweep.hits) == 1 and sweep.stopped == "exhausted" and not sweep.error


class TestRunner:
    @pytest.mark.asyncio
    async def test_logged_out_account_is_retired_and_keyword_goes_to_the_next(
            self, monkeypatch):
        ledger = _wire(monkeypatch, "instagram", [_session("a"), _session("b")])
        marked: list[tuple[str, str]] = []

        from backend.discovery import runner as R
        original = R.sessions_engine.mark_session_failed

        async def _mark(platform_id, session_id, reason="expired", detail=""):
            marked.append((session_id, reason))
            await original(platform_id, session_id, reason, detail)

        monkeypatch.setattr(R.sessions_engine, "mark_session_failed", _mark)

        class Disc:
            def __init__(self, options, ctx, anonymous: bool = False):
                self.sid = str(ctx or "").removeprefix("ctx-")

            async def sweep(self, keyword, tab):
                if self.sid == "a":
                    return FakeSweep(
                        hits=[], complete=False, stopped="logged-out",
                        error="login_required: the Instagram account was logged out")
                row = Row(url=f"https://www.instagram.com/{keyword}", target=keyword,
                          original_feed="", status="OK", profile_name=keyword)
                return FakeSweep(hits=[row])

        plat = R.sessions_engine.session_for_job.__self__.plat
        monkeypatch.setattr(plat, "discoverer", lambda: Disc)

        await _sweep(_job(["cyfirma"], "instagram", ["people"]), "instagram")

        assert ("a", "expired") in marked
        state = ledger.state[ledger._key("instagram", "people", "individual", "cyfirma")]
        assert state[0] == resilience.SATISFIED

    @pytest.mark.asyncio
    async def test_only_account_logged_out_leaves_the_keyword_owed(self, monkeypatch):
        ledger = _wire(monkeypatch, "instagram", [_session("a")])
        from backend.discovery import runner as R

        class Disc:
            def __init__(self, *a, **kw):
                pass

            async def sweep(self, keyword, tab):
                return FakeSweep(hits=[], complete=False, stopped="logged-out",
                                 error="login_required: logged out")

        plat = R.sessions_engine.session_for_job.__self__.plat
        monkeypatch.setattr(plat, "discoverer", lambda: Disc)

        await _sweep(_job(["cyfirma"], "instagram", ["people"]), "instagram")

        key = ledger._key("instagram", "people", "individual", "cyfirma")
        assert key in ledger.state
        assert ledger.state[key][0] != resilience.SATISFIED


# ------------------------------------------- the search endpoint moved (2026-12-09)

_FLAT = {"status": "ok", "has_more": False, "rank_token": "r",
         "list": [{"position": 0, "user": {"username": "aditya_cyfirma", "pk": "1",
                                            "full_name": "Aditya",
                                            "profile_pic_url": "https://c/a.jpg"}},
                  {"position": 1, "user": {"username": "cyfirmanda", "pk": "2",
                                            "profile_pic_url": "https://c/b.jpg"}}]}


class TestTopsearchFlat:
    def test_list_user_shape_is_read(self):
        names = [u.username for u in IG.iter_mobile_search_users(_FLAT)]
        assert names == ["aditya_cyfirma", "cyfirmanda"]

    def test_empty_list_is_an_answer_not_a_renamed_container(self):
        from backend.shared.schema_probe import SchemaProbe
        probe = SchemaProbe()
        assert list(IG.iter_mobile_search_users({"status": "ok", "list": []}, probe)) == []
        assert IG.K_USERS not in probe.broken_keys()

    @pytest.mark.asyncio
    async def test_flat_is_asked_first(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        disc, ctx = _disc([_resp(200, json.dumps(_FLAT))], _LOGGED_IN)
        sweep = await disc.sweep("cyfirma")
        assert len(sweep.hits) == 2
        assert sweep.stopped == "exhausted" and sweep.complete
        url = ctx.request.get.await_args_list[0].args[0]
        assert "/fbsearch/topsearch_flat/?query=cyfirma&context=user" in url

    @pytest.mark.asyncio
    async def test_a_404_moves_to_the_next_endpoint_and_remembers_it(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        legacy = {"status": "ok", "has_more": False,
                  "users": [{"username": "a", "pk": "1", "profile_pic_url": "https://c/a.jpg"}]}
        disc, ctx = _disc([_resp(404, "<html/>"), _resp(200, json.dumps(legacy)),
                           _resp(200, json.dumps(legacy))], _LOGGED_IN)
        first = await disc.sweep("one")
        assert len(first.hits) == 1 and first.stopped == "exhausted"
        urls = [c.args[0] for c in ctx.request.get.await_args_list]
        assert "topsearch_flat" in urls[0] and "/users/search/" in urls[1]
        await disc.sweep("two")                          # straight to the one that works
        assert "/users/search/?q=two" in ctx.request.get.await_args_list[2].args[0]

    @pytest.mark.asyncio
    async def test_every_endpoint_404_is_still_broken_and_owed(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        disc, _ = _disc([_resp(404), _resp(404), _resp(404)], _LOGGED_IN)
        sweep = await disc.sweep("cyfirma")
        assert not sweep.hits
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) == resilience.BROKEN


class TestFlatEmptyIsAnAnswer:
    _EMPTY = {"status": "ok", "list": [], "has_more": True, "page_token": "t", "rank_token": "r"}

    @pytest.mark.asyncio
    async def test_ok_empty_first_page_is_searched_nothing_found(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(IG.governor_for("instagram"), "healthy", lambda: True)
        disc, ctx = _disc([_resp(200, json.dumps(self._EMPTY))], _LOGGED_IN)
        sweep = await disc.sweep("zqxvbnmplkjh")
        assert sweep.stopped == "exhausted" and sweep.complete and not sweep.hits
        assert ctx.request.get.await_count == 1           # no extra pages asked for nothing

    @pytest.mark.asyncio
    async def test_under_pushback_it_stays_owed(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(IG.governor_for("instagram"), "healthy", lambda: False)
        disc, _ = _disc([_resp(200, json.dumps(self._EMPTY))], _LOGGED_IN)
        sweep = await disc.sweep("zqxvbnmplkjh")
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) == resilience.BROKEN

    @pytest.mark.asyncio
    async def test_a_failed_status_is_never_nothing_found(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        body = json.dumps({"status": "fail", "message": "something went wrong", "list": []})
        disc, _ = _disc([_resp(200, body), _resp(404)], _LOGGED_IN)
        sweep = await disc.sweep("zqxvbnmplkjh")
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) == resilience.BROKEN
