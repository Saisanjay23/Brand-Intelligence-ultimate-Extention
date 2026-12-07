"""Exercise persisted Discover requests through HTTP using an isolated local MongoDB."""
import asyncio
import os
import shutil
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import AutoReconnect

from backend.api import discovery
from backend.config.settings import settings
from backend.database import connection
from backend.database.repositories import discovery_job_repository as receipts
from backend.discovery.runner import CompletedSweep, DiscoveryRunner
from backend.shared.errors import DomainError
from backend.tools.offline_scan_replay import private_mongo


BODY = {"group_id": "restart-client", "individual_keywords": ["sample"],
        "platforms": ["instagram", "youtube"]}


@pytest.fixture(scope="module")
def mongo_uri(tmp_path_factory):
    executable = shutil.which("mongod")
    if executable is None and os.name == "nt":
        servers = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "MongoDB" / "Server"
        executable = next((str(p) for p in sorted(servers.glob("*/bin/mongod.exe"), reverse=True)), None)
    if executable is None:
        pytest.skip("The restart integration tests require a local mongod executable")
    with private_mongo(executable, tmp_path_factory.mktemp("discovery-restart")) as uri:
        yield uri


@pytest_asyncio.fixture
async def api(monkeypatch, mongo_uri):
    mongo = AsyncIOMotorClient(mongo_uri)
    monkeypatch.setattr(connection, "_client", mongo)
    monkeypatch.setattr(settings, "mongo_db_name", f"restart_test_{uuid4().hex}")
    app = FastAPI()
    app.include_router(discovery.router)

    @app.exception_handler(DomainError)
    async def domain_error(request, error):
        return JSONResponse({"detail": error.message}, status_code=error.status_code)

    def new_runner():
        runner = DiscoveryRunner()
        monkeypatch.setattr(discovery, "discovery_runner", runner)
        monkeypatch.setattr(runner, "_client_read", AsyncMock(return_value=(None, None)))
        monkeypatch.setattr(runner, "platform_readiness", AsyncMock(
            return_value=(["instagram"], {"youtube": "not available in fixture"})))
        monkeypatch.setattr(runner, "_alert_failures", lambda job: None)
        monkeypatch.setattr(runner, "_maybe_report", AsyncMock())
        return runner

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, new_runner
    finally:
        mongo.close()


async def submit(client, key, **changes):
    return await client.post("/discovery/jobs", headers={"Idempotency-Key": key}, json={**BODY, **changes})


async def fixture_sweep(job, platform, *_limits):
    progress = job.platforms[platform]
    progress.status = "done"
    progress.keywords_done = 1
    progress.found = job.found = 2
    progress.new = job.new = 1
    job.history.append(CompletedSweep(platform, platform.title(), "sample", "people", 1, 2, 1,
                                      "2026-01-01T00:00:00+00:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_lost_admission_runs_frozen_job_once(api, monkeypatch, restart):
    client, new_runner = api
    runner = new_runner()
    publish = receipts.publish
    saved_ids = []

    async def lose_ack(job_id, *args, **kwargs):
        assert await publish(job_id, *args, **kwargs)
        saved_ids.append(job_id)
        raise AutoReconnect("lost admission acknowledgement")

    with monkeypatch.context() as fault:
        fault.setattr(receipts, "publish", lose_ack)
        assert (await submit(client, "lost")).status_code == 503
    job_id, = saved_ids
    assert await runner.get(job_id) is None
    if restart:
        runner = new_runner()
    assert (await submit(client, "lost", max_results=7)).status_code == 409
    sweep = AsyncMock(side_effect=fixture_sweep)
    monkeypatch.setattr(runner, "_sweep_platform", sweep)
    with monkeypatch.context() as recovery:
        recovery.setattr(runner, "_client_read", AsyncMock(side_effect=AssertionError("rebuilt saved plan")))
        with monkeypatch.context() as fault:
            fault.setattr(receipts, "load_resume", AsyncMock(side_effect=AutoReconnect("retry load")))
            assert (await submit(client, "lost")).status_code == 503
        replies = await asyncio.gather(*(submit(client, "lost") for _ in range(3)))
        assert all(r.status_code == 202 and r.json()["job_id"] == job_id for r in replies)
        await (await runner.get(job_id)).task
        assert (await client.get(replies[0].json()["poll_url"])).json()["status"] == "done"
        assert (await submit(client, "lost")).json()["status"] == "done"
        sweep.assert_awaited_once()
    fresh = (await submit(client, "next-click")).json()
    assert fresh["job_id"] != job_id
    await (await runner.get(fresh["job_id"])).task
    assert sweep.await_count == 2


@pytest.mark.asyncio
async def test_new_runner_serves_the_original_job_before_and_after_retry(api, monkeypatch):
    client, new_runner = api
    original = new_runner()
    monkeypatch.setattr(original, "_sweep_platform", AsyncMock(side_effect=fixture_sweep))
    initial = await submit(client, "original-click")
    assert initial.status_code == 202, initial.text
    receipt = initial.json()
    job = await original.get(receipt["job_id"])
    await job.task
    old_state = (await client.get(receipt["poll_url"])).json()
    assert (old_state["status"], old_state["found"], old_state["new"], old_state["completed"]) == ("done", 2, 1, 1)
    assert len(old_state["history"]) == 1

    restarted = new_runner()
    sweep = AsyncMock(side_effect=fixture_sweep)
    monkeypatch.setattr(restarted, "_sweep_platform", sweep)
    restored = await client.get(receipt["poll_url"])
    assert restored.status_code == 200, restored.text
    for key in ("job_id", "status", "keywords", "total", "completed", "found", "new", "platforms",
                "history", "message", "started_at", "finished_at"):
        assert restored.json()[key] == old_state[key], key

    deliveries = await asyncio.gather(*(submit(client, "original-click") for _ in range(5)))
    for response in deliveries:
        assert response.status_code == 202
        assert response.json()["job_id"] == receipt["job_id"]
        assert response.json()["poll_url"] == receipt["poll_url"]
        assert response.json()["skipped"] == receipt["skipped"]
    stored = await receipts.get(receipt["job_id"])
    assert (await submit(client, "original-click", max_results=3)).status_code == 409
    assert await receipts.get(receipt["job_id"]) == stored
    restarted.platform_readiness.assert_not_awaited()
    sweep.assert_not_awaited()

    fresh = await submit(client, "new-click")
    assert fresh.status_code == 202
    new_job = await restarted.get(fresh.json()["job_id"])
    assert new_job.id != receipt["job_id"]
    await new_job.task
    sweep.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_job_stays_cancelled_after_restart(api, monkeypatch):
    client, new_runner = api
    first_runner = new_runner()
    started = asyncio.Event()

    async def wait_for_stop(job, *_):
        started.set()
        await job.cancel.wait()

    monkeypatch.setattr(first_runner, "_sweep_platform", wait_for_stop)
    accepted = (await submit(client, "cancelled-click")).json()
    job = await first_runner.get(accepted["job_id"])
    await asyncio.wait_for(started.wait(), 5)
    assert (await client.post(f"{accepted['poll_url']}/cancel")).json()["cancelled"]
    await asyncio.wait_for(job.task, 5)

    after_restart = new_runner()
    replay = await submit(client, "cancelled-click")
    assert replay.status_code == 202
    assert replay.json()["job_id"] == accepted["job_id"]
    assert (await client.get(accepted["poll_url"])).json()["status"] == "cancelled"
    after_restart.platform_readiness.assert_not_awaited()


@pytest.mark.asyncio
async def test_acknowledged_stop_survives_restart_before_worker_exits(api, monkeypatch):
    client, new_runner = api
    first = new_runner()
    started, finish = asyncio.Event(), asyncio.Event()

    async def blocked_sweep(job, *_):
        started.set()
        await finish.wait()

    monkeypatch.setattr(first, "_sweep_platform", blocked_sweep)
    response = (await submit(client, "stop")).json()
    job = await first.get(response["job_id"])
    try:
        await asyncio.wait_for(started.wait(), 5)
        stopped = await client.post(f"{response['poll_url']}/cancel")
        assert stopped.json()["cancelled"]
        restarted = new_runner()
        await restarted.recover_interrupted()
        status = (await client.get(response["poll_url"])).json()
        assert (status["job_id"], status["status"]) == (job.id, "cancelled")
    finally:
        finish.set()
        await asyncio.wait_for(job.task, 5)


@pytest.mark.asyncio
async def test_finished_search_survives_restart_while_pictures_are_settling(api, monkeypatch):
    client, new_runner = api
    first = new_runner()
    release = asyncio.Event()

    async def sweep(job, platform, *limits):
        await fixture_sweep(job, platform, *limits)
        job.track_avatar_task(asyncio.create_task(release.wait()))

    monkeypatch.setattr(first, "_sweep_platform", sweep)
    accepted = (await submit(client, "pictures")).json()
    job = await first.get(accepted["job_id"])
    async def wait_for_settling():
        while not (await receipts.get(job.id))["state"].get("avatars_settling"):
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(wait_for_settling(), 5)
        restarted = new_runner()
        await restarted.recover_interrupted()
        state = (await client.get(accepted["poll_url"])).json()
        assert (state["status"], state["completed"], state["avatars_settling"]) == ("done", 1, False)
        assert (await submit(client, "pictures")).json()["job_id"] == job.id
        restarted.platform_readiness.assert_not_awaited()
    finally:
        release.set()
        await asyncio.wait_for(job.task, 5)


@pytest.mark.asyncio
async def test_restart_preserves_partial_progress_and_fences_late_writes(api, monkeypatch):
    client, new_runner = api
    previous = new_runner()
    checkpointed, release = asyncio.Event(), asyncio.Event()

    async def stop_mid_scan(job, platform, *_limits):
        job.platforms[platform].status = "running"
        job.platforms[platform].keywords_done = 1
        job.platforms[platform].found = job.found = 3
        await previous._settle_cell(job, "individual", CompletedSweep(
            platform, platform.title(), "sample", "people", 1, 3, 0, "2026-01-01T00:00:00+00:00"))
        await previous._checkpoint(job)
        checkpointed.set()
        await release.wait()
        # Simulate the old owner's completion arriving after recovery.
        job.platforms[platform].status = "done"
        job.platforms[platform].keywords_done = 2

    monkeypatch.setattr(previous, "_sweep_platform", stop_mid_scan)
    changed = {"individual_keywords": ["sample", "pending"]}
    accepted = (await submit(client, "partial", **changed)).json()
    job = await previous.get(accepted["job_id"])
    try:
        await asyncio.wait_for(checkpointed.wait(), 5)
        restarted = new_runner()
        await restarted.recover_interrupted()
        paused = (await client.get(accepted["poll_url"])).json()
        assert paused["resume_required"] and paused["status"] == "queued"
        assert (await submit(client, "partial", max_results=3, **changed)).status_code == 409
        searches_by_job = {}

        async def complete_remaining(job, platform, *_):
            queue = await restarted._prepare_platform_queue(job, platform, job.tabs[platform])
            for item in queue:
                searches_by_job.setdefault(job.id, []).append(item.keyword)
                record = CompletedSweep(platform, platform.title(), item.keyword, "people", 1, 1, 0,
                                        "2026-01-02T00:00:00+00:00")
                await restarted._settle_cell(job, item.kw_type, record)
                job.found += 1
                job.platforms[platform].keywords_done += 1
                job.platforms[platform].found += 1
            job.platforms[platform].status = "done"

        monkeypatch.setattr(restarted, "_sweep_platform", complete_remaining)
        fresh = await submit(client, "another-click", **changed)
        assert fresh.status_code == 202
        fresh_id = fresh.json()["job_id"]
        assert fresh_id != job.id
        await (await restarted.get(fresh_id)).task
        assert searches_by_job[fresh_id] == ["sample", "pending"]
        replies = await asyncio.gather(*(submit(client, "partial", **changed) for _ in range(3)))
        assert all(r.status_code == 202 and r.json()["job_id"] == job.id for r in replies)
        await (await restarted.get(job.id)).task
        assert searches_by_job[job.id] == ["pending"]
    finally:
        release.set()
        await asyncio.wait_for(job.task, 5)
    final = (await client.get(accepted["poll_url"])).json()
    assert (final["status"], final["completed"], final["found"]) == ("done", 2, 4)
    assert not final["resume_required"]
    assert (await receipts.get(job.id))["state"]["found"] == 4


@pytest.mark.asyncio
async def test_restart_before_first_acknowledgement_preserves_reserved_id(api, monkeypatch):
    client, new_runner = api
    first = new_runner()
    entered, release = asyncio.Event(), asyncio.Event()

    async def interrupted_read(_):
        entered.set()
        await release.wait()
        raise ConnectionError("fixture stopped before admission")

    monkeypatch.setattr(first, "_client_read", interrupted_read)
    pending = asyncio.create_task(submit(client, "unacknowledged"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        saved = await connection.db()[receipts.COLLECTION].find_one({"group_id": BODY["group_id"]})
        assert saved and saved["status"] == "starting"
        restarted = new_runner()
        await restarted.recover_interrupted()
        monkeypatch.setattr(restarted, "_sweep_platform", fixture_sweep)
        replay = await submit(client, "unacknowledged")
        assert replay.status_code == 202, replay.text
        assert replay.json()["job_id"] == saved["job_id"]
        await (await restarted.get(saved["job_id"])).task
        snapshot = await client.get(replay.json()["poll_url"])
        assert snapshot.status_code == 200
        assert snapshot.json()["status"] == "done"
        restarted.platform_readiness.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    # The original launch's late failure handler cannot release the recovered receipt.
    assert (await receipts.get(saved["job_id"]))["status"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_before_first_poll", [False, True])
async def test_graceful_shutdown_is_resumable_and_stop_while_paused_is_final(api, monkeypatch, stop_before_first_poll):
    client, new_runner = api
    old = new_runner()
    entered = asyncio.Event()

    async def wait_for_shutdown(*args):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(old, "_sweep_platform", wait_for_shutdown)
    accepted = (await submit(client, "paused-stop")).json()
    await asyncio.wait_for(entered.wait(), 5)
    await asyncio.wait_for(old.shutdown(), 5)
    new = new_runner()
    if not stop_before_first_poll:
        paused = (await client.get(accepted["poll_url"])).json()
        assert (paused["status"], paused["resume_required"]) == ("queued", True)
    assert (await client.post(accepted["poll_url"] + "/cancel")).json()["cancelled"]
    retry = (await submit(client, "paused-stop")).json()
    assert (retry["job_id"], retry["status"]) == (accepted["job_id"], "cancelled")
    new.platform_readiness.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_during_resume_claim_cancels_the_original_job(api, monkeypatch):
    client, new_runner = api
    first = new_runner()
    started = asyncio.Event()

    async def wait_for_stop(job, *_):
        started.set()
        await job.cancel.wait()

    monkeypatch.setattr(first, "_sweep_platform", wait_for_stop)
    accepted = (await submit(client, "racing-stop")).json()
    await asyncio.wait_for(started.wait(), 5)
    await first.shutdown()
    restarted = new_runner()
    monkeypatch.setattr(restarted, "_sweep_platform", wait_for_stop)
    loading, release, cancellation_checked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    load, cancel = receipts.load_resume, receipts.cancel_paused

    async def hold_load(*args):
        loading.set()
        await release.wait()
        return await load(*args)

    async def try_paused(*args):
        result = await cancel(*args)
        cancellation_checked.set()
        return result

    monkeypatch.setattr(receipts, "load_resume", hold_load)
    monkeypatch.setattr(receipts, "cancel_paused", try_paused)
    retry = asyncio.create_task(submit(client, "racing-stop"))
    try:
        await asyncio.wait_for(loading.wait(), 5)
        stop = asyncio.create_task(client.post(accepted["poll_url"] + "/cancel"))
        await asyncio.wait_for(cancellation_checked.wait(), 5)
    finally:
        release.set()
    assert (await retry).json()["job_id"] == accepted["job_id"]
    assert (await asyncio.wait_for(stop, 5)).json()["cancelled"]
    await asyncio.wait_for((await restarted.get(accepted["job_id"])).task, 5)
    assert (await client.get(accepted["poll_url"])).json()["status"] == "cancelled"
