"""Keyword coverage and stealth hardening (2026-11-18).

KEYWORD COVERAGE -- a keyword never searched must never read as searched:
  1. A full run resets every planned cell to owed, so a HARD stop (or a
     crash) cannot leave last night's "satisfied" standing on a keyword
     tonight's run never reached. Gap-closing runs leave covered cells alone.
  2. A sweep cut short (time budget, Stop, stuck cursor) that brought back
     NOTHING stays owed in the ledger.
  3. Instagram: two empty pages in a row is not a confirmed "nobody".
  4. Scheduler: a client whose owed count is unknown, whose turn found no
     free account, or whose read failed is retried in the gap-closing lap,
     and a failed read is not reported as "deleted".

STEALTH -- harder to spot at the same volume:
  5. One challenge on Instagram/Threads rests every account from this IP.
  6. Each Instagram account has its own, stable app device identity.
  7. Instagram discovery stops on a warning popup or a challenge page.
  8. Accounts and tabs do not start on an exact 0/2/4-second beat.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.database.repositories import coverage_repository as coverage_repo
from backend.discovery import runner as R
from backend.platforms.instagram import discovery_engine as IG
from backend.services import scheduler_service as S
from backend.services.scheduler_service import OWED_UNKNOWN, SchedulerEngine
from backend.shared import pushback as pb
from backend.shared import resilience
from backend.shared.pushback import CHALLENGED, THROTTLED, Signal
from backend.shared.warning_dialog import JS_DIALOG_TEXT
from backend.tests.test_keyword_coverage import (FakeLedger, FakeSweep, _job, _session,
                                                 _sweep, _wire)


@pytest.fixture(autouse=True)
def _fresh_governors():
    pb.reset_all()
    yield
    pb.reset_all()


def _satisfied(ledger: FakeLedger, platform: str, tab: str, *terms: str) -> None:
    for t in terms:
        ledger.state[ledger._key(platform, tab, "individual", t)] = (resilience.SATISFIED, "exhausted")


# ================================================================ coverage

class TestAFullRunStartsEveryCellOwed:
    @pytest.mark.asyncio
    async def test_a_hard_stop_leaves_last_nights_covered_keywords_owed(self, monkeypatch):
        """Covered yesterday, never reached today because the job was
        hard-cancelled while waiting for an account: owed, by name."""
        ledger = FakeLedger()
        _satisfied(ledger, "twitter", "people", "kw0", "kw1")
        _wire(monkeypatch, "twitter", [_session("a")], ledger=ledger)

        async def _hard_stop(platform_id, *, wait_s=0.0):
            raise asyncio.CancelledError()

        monkeypatch.setattr(R.sessions_engine, "session_for_job", _hard_stop)
        job = _job(["kw0", "kw1"], "twitter", ["people"])

        with pytest.raises(asyncio.CancelledError):
            await _sweep(job, "twitter")

        assert ledger.owed_now() == {("twitter", "people", "kw0"), ("twitter", "people", "kw1")}
        assert "hard-stopped" in ledger.reason_for("twitter", "people", "kw0")

    @pytest.mark.asyncio
    async def test_a_gap_closing_run_leaves_covered_cells_alone(self, monkeypatch):
        ledger = FakeLedger(owed_cells=[{"kw_type": "individual", "search": "kw1", "tab": "people"}])
        _satisfied(ledger, "twitter", "people", "kw0")
        _wire(monkeypatch, "twitter", [_session("a")], ledger=ledger)
        job = _job(["kw0", "kw1"], "twitter", ["people"], only_owed=True)

        await _sweep(job, "twitter")

        assert ledger.state[ledger._key("twitter", "people", "individual", "kw0")][0] == \
            resilience.SATISFIED
        assert ledger.owed_now() == set()

    @pytest.mark.asyncio
    async def test_the_repository_resets_outcome_only_on_a_fresh_plan(self, monkeypatch):
        written: list = []

        async def _write(ops, what):
            written.extend(ops)
            return len(ops)

        monkeypatch.setattr(coverage_repo, "_write", _write)
        plan = [SimpleNamespace(search="Acme", kw_type="individual", parent="Acme")]

        await coverage_repo.plan("c1", "j1", "twitter", ["people"], plan, fresh=True)
        await coverage_repo.plan("c1", "j1", "twitter", ["people"], plan)
        fresh, gap = (op._doc for op in written)

        assert fresh["$set"]["outcome"] == coverage_repo.NEVER
        assert "outcome" not in fresh["$setOnInsert"]
        assert "covered_at" not in fresh["$set"]          # the last good sweep stays on record
        assert "outcome" not in gap["$set"]
        assert gap["$setOnInsert"]["outcome"] == coverage_repo.NEVER


def _plat(monkeypatch):
    """The fake platform `_wire` installed, so a test can swap its engine."""
    return R.sessions_engine.session_for_job.__self__.plat


class TestACutShortSweepWithNothingStaysOwed:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop", ["cap:seconds", "cancelled", "cap:pages"])
    async def test_zero_results_is_owed(self, monkeypatch, stop):
        ledger = _wire(monkeypatch, "twitter", [_session("a")])

        class Empty:
            def __init__(self, *a, **kw):
                pass

            async def sweep(self, keyword, tab):
                return FakeSweep(hits=[], complete=False, stopped=stop)

        monkeypatch.setattr(_plat(monkeypatch), "discoverer", lambda: Empty)
        await _sweep(_job(["kw0"], "twitter", ["people"]), "twitter")

        assert ledger.state[ledger._key("twitter", "people", "individual", "kw0")] == \
            (resilience.BROKEN, stop)

    @pytest.mark.asyncio
    async def test_a_cut_short_sweep_that_found_people_still_counts(self, monkeypatch):
        from backend.shared.models.row import Row
        ledger = _wire(monkeypatch, "twitter", [_session("a")])

        class Some:
            def __init__(self, *a, **kw):
                pass

            async def sweep(self, keyword, tab):
                row = Row(url="https://x/a", target=keyword, original_feed="",
                          status="OK", profile_name="a")
                return FakeSweep(hits=[row], complete=False, stopped="cap:seconds")

        monkeypatch.setattr(_plat(monkeypatch), "discoverer", lambda: Some)
        await _sweep(_job(["kw0"], "twitter", ["people"]), "twitter")

        assert ledger.state[ledger._key("twitter", "people", "individual", "kw0")][0] == \
            resilience.TRUNCATED


def _ig(pages: list[dict], extra: list[dict] | None = None):
    responses = []
    for data in pages + (extra or []):
        r = MagicMock()
        r.status = 200
        r.text = AsyncMock(return_value=json.dumps(data))
        responses.append(r)
    ctx = MagicMock()
    ctx.new_page = AsyncMock(side_effect=RuntimeError("no browser in tests"))
    ctx.request.get = AsyncMock(side_effect=responses)
    return IG.Discovery(SimpleNamespace(max_pages=0, max_results=0, timeout=5), ctx, vendor=False), ctx


class TestInstagramTwoEmptyPagesAreNotNobody:
    @pytest.mark.asyncio
    async def test_empty_then_empty_is_not_satisfied(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        empty = {"status": "ok", "users": [], "has_more": True, "page_token": "p"}
        disc, _ = _ig([dict(empty, page_token="p0"), dict(empty, page_token="p1")],
                      extra=[{"users": []}])                 # the web fallback, empty too
        sweep = await disc.sweep("acme")
        assert not sweep.hits
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) != resilience.SATISFIED

    @pytest.mark.asyncio
    async def test_found_then_nothing_new_is_still_the_end(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        users = [{"username": "a", "pk": "1", "profile_pic_url": "https://c/a.jpg"}]
        page = {"status": "ok", "users": users, "has_more": True}
        disc, _ = _ig([dict(page, page_token="p0"), dict(page, page_token="p1")])
        sweep = await disc.sweep("acme")
        assert sweep.stopped == "no-new-results" and sweep.complete


# ---------------------------------------------------------------- scheduler

def _engine(monkeypatch) -> SchedulerEngine:
    engine = SchedulerEngine()

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(engine, "_flush", _noop)
    monkeypatch.setattr(engine, "_set_current", _noop)
    monkeypatch.setattr(engine, "_rest_between_clients", _noop)
    return engine


class TestTheLapComesBackForUnknowns:
    @pytest.mark.asyncio
    async def test_unknown_after_a_real_check_is_retried(self, monkeypatch):
        engine = _engine(monkeypatch)
        lapped: list[str] = []

        async def _run_entry(entry, *, only_owed=False):
            lapped.append(entry["client_id"])

        monkeypatch.setattr(engine, "_run_entry", _run_entry)
        entries = [
            {"client_id": "owes", "owed": 3, "owed_checked": True, "swept": True},
            {"client_id": "unknown", "owed": OWED_UNKNOWN, "owed_checked": True, "swept": False},
            {"client_id": "never-asked", "owed": OWED_UNKNOWN, "swept": False},
            {"client_id": "clean", "owed": 0, "owed_checked": True, "swept": True},
        ]
        await engine._close_gaps(entries)
        assert lapped == ["owes", "unknown"]

    @pytest.mark.asyncio
    async def test_a_failed_client_read_is_a_failed_turn_not_a_deleted_client(self, monkeypatch):
        engine = _engine(monkeypatch)
        monkeypatch.setattr(S.clients_db, "try_get",
                            AsyncMock(side_effect=RuntimeError("mongo timeout")))
        entry = {"client_id": "c1", "name": "c1", "owed": OWED_UNKNOWN}

        await engine._run_entry(entry)

        assert entry["status"] == "failed"
        assert "deleted" not in entry["message"] and "mongo timeout" in entry["message"]
        assert entry["owed"] == OWED_UNKNOWN and entry["owed_checked"] is True

    @pytest.mark.asyncio
    async def test_a_client_that_does_not_exist_is_still_reported_deleted(self, monkeypatch):
        engine = _engine(monkeypatch)
        monkeypatch.setattr(S.clients_db, "try_get", AsyncMock(return_value=None))
        entry = {"client_id": "gone", "name": "gone", "owed": OWED_UNKNOWN}
        await engine._run_entry(entry)
        assert entry["status"] == "skipped" and "no longer in the directory" in entry["message"]

    @pytest.mark.asyncio
    async def test_waiting_for_a_cancelled_job_to_settle(self, monkeypatch):
        engine = _engine(monkeypatch)
        monkeypatch.setattr(S, "_POLL_S", 0.01)
        job = SimpleNamespace(status="running")

        async def _settle_later():
            await asyncio.sleep(0.05)
            job.status = "cancelled"

        task = asyncio.create_task(_settle_later())
        await engine._await_settled(job, timeout_s=2.0)
        await task
        assert job.status == "cancelled"


class TestTheRunnerRefusesAClientItCannotRead:
    @pytest.mark.asyncio
    async def test_a_failed_read_refuses_to_start(self, monkeypatch):
        runner = R.DiscoveryRunner()

        async def _broken(group_id):
            return None, RuntimeError("mongo timeout")

        monkeypatch.setattr(runner, "_client_read", _broken)
        with pytest.raises(RuntimeError, match="permutations would be silently skipped"):
            await runner.start(group_id="c1", individual_keywords=["acme"], domain_keywords=[])


# ================================================================ stealth

class TestOneChallengeRestsEveryMetaAccount:
    def test_one_challenge_opens_the_instagram_breaker(self):
        gov = pb.governor_for("instagram")
        gov.record(Signal(CHALLENGED, "we suspect automated behavior"))
        assert gov.is_open() and "challenged" in gov.open_reason()

    def test_threads_shares_it(self):
        pb.governor_for("threads").record(Signal(CHALLENGED, "checkpoint"))
        assert pb.governor_for("instagram").is_open()

    def test_one_throttle_does_not(self):
        gov = pb.governor_for("instagram")
        gov.record(Signal(THROTTLED, "please wait"))
        assert not gov.is_open()

    def test_other_platforms_keep_the_threshold(self):
        gov = pb.governor_for("facebook")
        gov.record(Signal(CHALLENGED, "checkpoint"))
        assert not gov.is_open()


class TestEachAccountIsItsOwnPhone:
    def test_stable_per_account(self):
        assert IG.app_ua_for("12345") == IG.app_ua_for("12345")

    def test_accounts_differ(self):
        assert len({IG.app_ua_for(str(i)) for i in range(40)}) > 1

    def test_only_the_device_varies(self):
        for i in range(40):
            ua = IG.app_ua_for(str(i))
            assert ua.startswith("Instagram 219.0.0.12.117 Android (")
            assert ua.endswith("; en_US; 314660328)")

    def test_an_unknown_account_keeps_the_measured_string(self):
        assert IG.app_ua_for("") == IG.MOBILE_UA

    @pytest.mark.asyncio
    async def test_the_route_sends_this_accounts_identity(self):
        route = MagicMock()
        route.request.headers = {"user-agent": "Chrome/153", "sec-ch-ua": '"Chrome"'}
        route.continue_ = AsyncMock()
        ua = IG.app_ua_for("777")
        await IG._swap_to_app_ua(route, ua=ua)
        assert route.continue_.call_args.kwargs["headers"]["user-agent"] == ua

    @pytest.mark.asyncio
    async def test_read_from_the_accounts_own_cookie(self):
        ctx = MagicMock()
        ctx.cookies = AsyncMock(return_value=[{"name": "ds_user_id", "value": "777"}])
        disc = IG.Discovery(SimpleNamespace(max_pages=0, max_results=0, timeout=5), ctx,
                            vendor=False)
        assert await disc._app_ua() == IG.app_ua_for("777")


def _warned_tab(dialog: str = "", url: str = "https://www.instagram.com/"):
    tab = MagicMock()
    tab.is_closed = MagicMock(return_value=False)
    tab.route = AsyncMock()
    tab.goto = AsyncMock()
    tab.url = url
    searches: list = []

    async def _evaluate(script, *a, **kw):
        if script == JS_DIALOG_TEXT:
            return dialog
        searches.append(a)
        return {"status": 200, "text": json.dumps({"status": "ok", "users": [], "has_more": False})}

    tab.evaluate = AsyncMock(side_effect=_evaluate)
    return tab, searches


class TestInstagramStopsOnAWarning:
    async def _run(self, monkeypatch, tab):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        ctx = MagicMock()
        ctx.new_page = AsyncMock(return_value=tab)
        ctx.request.get = AsyncMock()
        disc = IG.Discovery(SimpleNamespace(max_pages=0, max_results=0, timeout=5), ctx,
                            vendor=False)
        return await disc.sweep("acme"), ctx

    @pytest.mark.asyncio
    async def test_a_popup_ends_the_keyword_before_any_search(self, monkeypatch):
        tab, searches = _warned_tab(dialog="We suspect automated behavior on your account")
        sweep, ctx = await self._run(monkeypatch, tab)
        assert sweep.stopped == "checkpoint" and not sweep.complete
        assert searches == [] and not ctx.request.get.called
        assert resilience.sweep_outcome(sweep.stopped, sweep.complete) == resilience.BROKEN
        assert pb.governor_for("instagram").is_open()

    @pytest.mark.asyncio
    async def test_a_challenge_page_ends_it_too(self, monkeypatch):
        tab, searches = _warned_tab(url="https://www.instagram.com/challenge/?next=/")
        sweep, _ = await self._run(monkeypatch, tab)
        assert sweep.stopped == "checkpoint" and searches == []

    @pytest.mark.asyncio
    async def test_no_warning_searches_normally(self, monkeypatch):
        tab, searches = _warned_tab()
        sweep, _ = await self._run(monkeypatch, tab)
        assert sweep.stopped == "exhausted" and len(searches) == 1


class TestStartsAreNotOnTheBeat:
    def test_zero_step_stays_zero(self):
        assert R._jittered_stagger(3, 0.0) == 0.0

    def test_same_average_spacing_with_jitter(self):
        values = [R._jittered_stagger(2, 2.0) for _ in range(200)]
        assert all(4.0 <= v <= 6.0 for v in values)
        assert len({round(v, 3) for v in values}) > 1
