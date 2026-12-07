"""A restarted worker uses only the original job's unfinished search cells."""
from unittest.mock import AsyncMock

import pytest

from backend.discovery import runner as R
from backend.tests.test_discovery_retries_and_enrichment import _hit, _wire
from backend.tests.test_keyword_coverage import FakeSweep, _job, _session, _sweep


@pytest.fixture
def durable(monkeypatch):
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(R.receipts, "record_cell", write)
    monkeypatch.setattr(R.DiscoveryRunner, "_checkpoint", AsyncMock())
    monkeypatch.setattr(R, "_mark_new_window", AsyncMock())
    return write


@pytest.mark.asyncio
async def test_gap_selection_includes_new_tabs_and_survives_other_clicks(monkeypatch, durable):
    tabs = ["people", "pages"]
    job = _job(["Term", "New"], "facebook", tabs, only_owed=True)
    job.durable = True
    covered = AsyncMock(return_value={("facebook", "individual", "term", "people")})
    monkeypatch.setattr(R.coverage_db, "covered_cells", covered)
    runner = R.DiscoveryRunner()
    await runner._freeze_scope(job, ["facebook"])
    covered.side_effect = AssertionError("a retry must use the original selection")
    monkeypatch.setattr(R.coverage_db, "owed", AsyncMock(side_effect=AssertionError("live ledger")))
    plan = AsyncMock(return_value=3)
    monkeypatch.setattr(R.coverage_db, "plan", plan)
    original = await runner._prepare_platform_queue(job, "facebook", tabs)
    assert [(i.keyword, i.tabs) for i in original] == [("Term", ("pages",)), ("New", tuple(tabs))]
    job.resuming = True
    job.settled_cells[("facebook", "individual", "new", "pages")] = {}
    recovered = await runner._prepare_platform_queue(job, "facebook", tabs)
    assert [(i.keyword, i.tabs) for i in recovered] == [("Term", ("pages",)), ("New", ("people",))]
    assert all(not c.kwargs["fresh"] for c in plan.await_args_list)
    covered.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_worker_skips_finished_tab_and_preserves_progress(monkeypatch, durable):
    monkeypatch.setattr(R.DiscoveryRunner, "platform_readiness", AsyncMock(return_value=(["facebook"], {})))
    async def success(sid, keyword, tab, on_progress, calls):
        return FakeSweep(hits=[_hit(keyword, tab)])

    _, calls, _ = _wire(monkeypatch, "facebook", [_session("a")], success)
    tabs = ["people", "pages", "groups"]
    job = _job(["Key"], "facebook", tabs)
    job.durable = job.resuming = True
    done = R.CompletedSweep("facebook", "Facebook", "Key", "pages", 0.2, 3, 1, "12:30:25")
    job.settled_cells[("facebook", "individual", "key", "pages")] = done.to_dict()
    prog = job.platforms["facebook"]
    prog.keywords_done, prog.found, prog.new = 1, 3, 1
    job.found, job.new = 3, 1
    job.history.append(done)
    await _sweep(job, "facebook")
    assert dict(calls) == {("Key", "people"): 1, ("Key", "groups"): 1}
    assert (prog.status, prog.keywords_done, prog.keywords_total, prog.found, prog.new) == (
        "done", 3, 3, 5, 3)
    assert [call.args[5] for call in durable.await_args_list] == ["people", "groups"]
    assert len(job.settled_cells) == 3

    claim = AsyncMock(side_effect=AssertionError("no remaining tabs"))
    monkeypatch.setattr(R.DiscoveryRunner, "_claim_sessions", claim)
    await _sweep(job, "facebook")
    claim.assert_not_awaited()
    assert dict(calls) == {("Key", "people"): 1, ("Key", "groups"): 1}
    assert (prog.keywords_done, prog.keywords_total) == (3, 3)


@pytest.mark.asyncio
async def test_retryable_attempt_does_not_complete_a_cell(monkeypatch, durable):
    async def stall_once(sid, keyword, tab, on_progress, calls):
        if calls[(keyword, tab)] == 1:
            return FakeSweep(hits=[], stopped="stalled", complete=False)
        return FakeSweep(hits=[_hit(keyword, tab)])

    _, calls, _ = _wire(monkeypatch, "twitter", [_session("a")], stall_once)
    job = _job(["term"], "twitter", ["people"])
    job.durable = True
    prog = await _sweep(job, "twitter")
    assert calls[("term", "people")] == 2
    durable.assert_awaited_once()
    result = durable.await_args.args[-1]
    assert (prog.keywords_done, result["complete"], result["hits_found"]) == (1, True, 1)


@pytest.mark.asyncio
async def test_lost_ownership_stops_this_worker_without_retrying_search(monkeypatch, durable):
    async def success(sid, keyword, tab, on_progress, calls):
        return FakeSweep(hits=[_hit(keyword, tab)])

    _, calls, _ = _wire(monkeypatch, "twitter", [_session("a")], success)
    durable.return_value = False
    job = _job(["one", "two"], "twitter", ["people"])
    job.durable = True
    with pytest.raises(R.StorageUnavailableError, match="no longer owns"):
        await _sweep(job, "twitter")
    assert dict(calls) == {("one", "people"): 1}
    assert not job.settled_cells
