"""Repeated HTTP delivery of a Discover action must start exactly one job."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pymongo.errors import AutoReconnect

from backend.api import discovery
from backend.database.repositories import discovery_job_repository as receipts
from backend.discovery.runner import DiscoveryRunner
from backend.shared.errors import DomainError


BODY = {"group_id": "sample", "individual_keywords": ["sample"], "platforms": ["instagram", "youtube"]}


@pytest.fixture
def memory_receipts(monkeypatch):
    """Isolate HTTP unit tests from Mongo; test_discovery_restart exercises the real store."""
    by_key = {}
    by_id = {}

    async def reserve(group_id, request_id, fingerprint, proposed_job_id, options, owner):
        key = group_id, request_id
        if key in by_key:
            return deepcopy(by_key[key]), False
        doc = {"group_id": group_id, "request_id": request_id, "fingerprint": fingerprint,
               "job_id": proposed_job_id, "owner": owner, "status": "starting", "accepted": None,
               "state": {"group_id": group_id, "job_id": proposed_job_id, "status": "queued",
                         "keywords": options["individual_keywords"] + options["domain_keywords"],
                         "message": "", "total": 0, "completed": 0, "found": 0, "new": 0, "platforms": []}}
        by_key[key] = by_id[proposed_job_id] = doc
        return deepcopy(doc), True

    async def publish(job_id, owner, state, accepted=None, *, manifest=None):
        doc = by_id[job_id]
        if doc["owner"] != owner or doc["status"] not in receipts.ACTIVE:
            return False
        doc.update(status=state["status"], state=deepcopy(state))
        if manifest is not None:
            doc["manifest"] = deepcopy(manifest)
        if accepted is not None:
            doc["accepted"] = deepcopy(accepted)
        return True

    async def release(job_id, owner):
        doc = by_id.get(job_id)
        if doc and doc["owner"] == owner and doc["status"] == "starting":
            del by_id[job_id], by_key[(doc["group_id"], doc["request_id"])]
            return True
        return False

    monkeypatch.setattr(receipts, "reserve", reserve)
    monkeypatch.setattr(receipts, "publish", publish)
    monkeypatch.setattr(receipts, "release_failed_start", release)
    monkeypatch.setattr(receipts, "get", AsyncMock(side_effect=lambda job_id: deepcopy(by_id.get(job_id))))

    async def load_saved(job_id, owner, *, status):
        doc = by_id[job_id]
        assert (doc["owner"], doc["status"]) == (owner, status)
        return {**deepcopy(doc), "completed_cells": {}}

    monkeypatch.setattr(receipts, "load_resume", load_saved)


@pytest.fixture
def runner(monkeypatch, memory_receipts):
    engine = DiscoveryRunner()
    monkeypatch.setattr(discovery, "discovery_runner", engine)
    monkeypatch.setattr(discovery.coverage_db, "miss", AsyncMock())
    monkeypatch.setattr(engine, "_client_read", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(engine, "platform_readiness", AsyncMock(return_value=([], {"instagram": "offline"})))
    monkeypatch.setattr(engine, "_alert_failures", lambda job: None)
    return engine


@pytest_asyncio.fixture
async def client(runner):
    app = FastAPI()
    app.include_router(discovery.router)

    @app.exception_handler(DomainError)
    async def domain_error(request, error):
        return JSONResponse({"detail": error.message}, status_code=error.status_code)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def send(client, key=None, **changes):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return await client.post("/discovery/jobs", json={**BODY, **changes}, headers=headers)


@pytest.mark.asyncio
async def test_retries_and_new_clicks(client, runner):
    deliveries = await asyncio.gather(*(send(client, "same-click") for _ in range(12)))
    assert all(r.status_code == 202 for r in deliveries)
    accepted = deliveries[0].json()
    assert all(r.json() == accepted for r in deliveries)
    assert runner.platform_readiness.await_count == 1
    assert (await client.get(accepted["poll_url"])).status_code == 200

    conflict = await send(client, "same-click", max_results=5)
    assert conflict.status_code == 409
    # Completed jobs still answer a redelivery, including the original skipped reasons.
    assert (await send(client, "same-click")).json() == accepted
    other_clicks = [await send(client, "new-click"), await send(client, "same-click", group_id="other"),
                    await send(client), await send(client)]
    assert len({r.json()["job_id"] for r in [deliveries[0], *other_clicks]}) == 5


@pytest.mark.asyncio
async def test_dropped_connection_during_launch_and_conflicting_inflight_request(client, runner, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_read(_):
        entered.set()
        await release.wait()
        return None, None

    read = AsyncMock(side_effect=blocked_read)
    monkeypatch.setattr(runner, "_client_read", read)
    first = asyncio.create_task(send(client, "dropped"))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        response = await asyncio.wait_for(send(client, "dropped", only_owed=True), 2)
        assert response.status_code == 409
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        retry = asyncio.create_task(send(client, "dropped"))
    finally:
        release.set()
    assert (await retry).status_code == 202
    assert read.await_count == runner.platform_readiness.await_count == 1


@pytest.mark.asyncio
async def test_failed_start_can_be_retried(client, runner):
    runner._client_read.side_effect = [RuntimeError("temporary failure"), (None, None)]
    with pytest.raises(RuntimeError, match="temporary failure"):
        await send(client, "retry")
    good = await send(client, "retry")
    assert good.status_code == 202
    assert (await send(client, "retry")).json() == good.json()
    assert runner.platform_readiness.await_count == 1


@pytest.mark.asyncio
async def test_no_scan_starts_when_the_durable_claim_is_unavailable(client, runner, monkeypatch):
    with monkeypatch.context() as offline:
        offline.setattr(receipts, "reserve", AsyncMock(side_effect=AutoReconnect("fixture outage")))
        response = await send(client, "same-key")
        assert response.status_code == 503
        runner.platform_readiness.assert_not_awaited()
    accepted = await send(client, "same-key")
    assert accepted.status_code == 202
    assert (await send(client, "same-key")).json()["job_id"] == accepted.json()["job_id"]
    runner.platform_readiness.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_mongo_acknowledgement_reuses_the_committed_reservation(client, runner, monkeypatch):
    reserve = receipts.reserve
    reserved_ids = []

    async def lose_ack(*args):
        doc, created = await reserve(*args)
        reserved_ids.append(doc["job_id"])
        if created:
            raise AutoReconnect("fixture lost write acknowledgement")
        return doc, created

    monkeypatch.setattr(receipts, "reserve", lose_ack)
    assert (await send(client, "lost-ack")).status_code == 503
    runner.platform_readiness.assert_not_awaited()
    recovered = await send(client, "lost-ack")
    assert recovered.status_code == 202
    assert reserved_ids == [recovered.json()["job_id"]] * 2
    runner.platform_readiness.assert_awaited_once()


@pytest.mark.asyncio
async def test_admission_committed_before_dispatch_is_pollable_after_a_lost_ack(client, runner, monkeypatch):
    publish = receipts.publish
    job_ids = []

    async def lose_admission_ack(job_id, owner, state, accepted=None, *, manifest=None):
        await publish(job_id, owner, state, accepted, manifest=manifest)
        job_ids.append(job_id)
        raise AutoReconnect("fixture lost admission acknowledgement")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(receipts, "publish", lose_admission_ack)
        assert (await send(client, "lost-admission")).status_code == 503
    retry = await send(client, "lost-admission")
    assert retry.status_code == 202
    assert job_ids == [retry.json()["job_id"]]
    assert retry.json()["status"] == "done"
    poll = await client.get(retry.json()["poll_url"])
    assert poll.status_code == 200
    assert "no platform" in poll.json()["message"]
    assert (await send(client, "lost-admission")).json() == retry.json()
    runner.platform_readiness.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_click_while_running_and_retry_after_cancellation(client, runner, monkeypatch):
    async def offline_job(job, *_):
        job.status = "running"
        await job.cancel.wait()
        job.status = "cancelled"

    monkeypatch.setattr(runner, "_run", offline_job)
    runner.platform_readiness.return_value = (["instagram", "youtube"], {})
    first = (await send(client, "running")).json()
    second = (await send(client, "another-click")).json()
    jobs = [await runner.get(reply["job_id"]) for reply in (first, second)]
    try:
        assert jobs[0].id != jobs[1].id
        assert all(job.status == "running" for job in jobs)
        assert (await send(client, "running")).json()["job_id"] == jobs[0].id
    finally:
        for job in jobs:
            await client.post(f"/discovery/jobs/{job.id}/cancel")
        await asyncio.gather(*(job.task for job in jobs))
    replay = (await send(client, "running")).json()
    assert (replay["job_id"], replay["status"]) == (jobs[0].id, "cancelled")
    assert runner.platform_readiness.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("eviction", ["ttl", "capacity"])
async def test_memory_eviction_preserves_the_durable_receipt(client, runner, eviction):
    runner._store.max_jobs = 1
    first = (await send(client, "click")).json()
    if eviction == "ttl":
        job = await runner.get(first["job_id"])
        job.created_at -= runner._store.ttl_seconds + 1
    else:
        await send(client, "different-click")
    assert (await send(client, "click")).json()["job_id"] == first["job_id"]
    assert (await client.get(first["poll_url"])).status_code == 200
    assert runner.platform_readiness.await_count == (1 if eviction == "ttl" else 2)
