"""Exercise receipt races and owner fencing on an isolated local MongoDB."""

import asyncio
import shutil

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from backend.database.repositories import discovery_job_repository as receipts
from backend.tools.offline_scan_replay import private_mongo


@pytest.fixture(scope="module")
def mongo_uri(tmp_path_factory):
    binary = shutil.which("mongod")
    if binary is None:
        pytest.skip("requires a local mongod on PATH")
    with private_mongo(binary, tmp_path_factory.mktemp("discovery-receipts")) as uri:
        yield uri


@pytest.mark.asyncio
async def test_simultaneous_deliveries_and_restart(mongo_uri, monkeypatch):
    client = AsyncIOMotorClient(mongo_uri)
    monkeypatch.setattr(receipts, "db", lambda: client.receipt_races)
    try:
        await receipts.ensure_indexes()
        opts = {"platforms": ["instagram", "youtube"], "individual_keywords": ["sample"]}
        responses = await asyncio.gather(*(
            receipts.reserve("client", "click", b"opts", f"job-{i}", opts, "worker-A")
            for i in range(20)
        ))
        assert sum(created for _, created in responses) == 1
        assert len({doc["job_id"] for doc, _ in responses}) == 1
        assert responses[0][0]["state"]["keywords"] == ["sample"]
        assert "options" not in responses[0][0]
        first = responses[0][0]["job_id"]
        accepted = {"job_id": first, "status": "queued"}
        assert await receipts.publish(first, "worker-A", {"status": "running"}, accepted)

        # A new process reconnects to the existing database with no Python state.
        client.close()
        client = AsyncIOMotorClient(mongo_uri)
        same, created = await receipts.reserve("client", "click", b"other", "unused", {}, "worker-B")
        assert not created
        assert (same["job_id"], same["fingerprint"], same["accepted"]) == (first, b"opts", accepted)
        assert (await receipts.get(first))["job_id"] == first
        assert [d["job_id"] async for d in receipts.recovery_candidates("worker-B")] == [first]
        final = {"status": "failed", "message": "Server restarted.", "found": 12}
        assert not await receipts.interrupt(first, "wrong-owner", final)
        interrupted = await asyncio.gather(*(receipts.interrupt(first, "worker-A", final) for _ in range(2)))
        assert sum(interrupted) == 1
        assert not await receipts.publish(first, "worker-A", {"status": "done"})
        assert not await receipts.release_failed_start(first, "worker-A")
        assert [doc async for doc in receipts.recovery_candidates("later")] == []
        assert (await receipts.get(first))["state"] == final

        owner = "worker-B"
        fresh, created = await receipts.reserve("client", "fresh-click", b"opts", "fresh", opts, owner)
        assert created and fresh["job_id"] != first
        other, created = await receipts.reserve("other-client", "click", b"opts", "other", opts, owner)
        assert created and other["job_id"] != first
        skipped = {"job_id": "other", "status": "done", "platforms_queued": []}
        assert await receipts.publish("other", owner, {"status": "done"}, skipped)
        assert (await receipts.get("other"))["accepted"] == skipped
        assert not await receipts.release_failed_start("fresh", "superseded")
        assert await receipts.release_failed_start("fresh", owner)
        assert await receipts.get("fresh") is None
    finally:
        client.close()


@pytest.mark.asyncio
async def test_completion_receipts_survive_two_owner_transfers_and_lost_ack(mongo_uri, monkeypatch):
    client = AsyncIOMotorClient(mongo_uri)
    monkeypatch.setattr(receipts, "db", lambda: client.resume_fences)
    try:
        job_id = "job"
        await receipts.reserve("client", "key", b"fingerprint", job_id, {}, "first")
        plan = {"version": 1, "tabs": {"platform": ["tab"]}, "scope": None,
                "keyword_plan": [{"kw_type": "domain", "search": "Example.Name"}],
                "targets": [{"parent": "large", "terms": ["x" * 1_100_000]}]}
        state = {"status": "queued", "platforms": []}
        assert await receipts.publish(job_id, "first", state, {"job_id": job_id}, manifest=plan)
        assert (await receipts.get(job_id))["manifest"].get("pages", 0) >= 2
        cell = ("platform", "domain", "Example.Name", "tab")
        assert await receipts.record_cell(job_id, "first", *cell, {"hits_found": 3})
        assert await receipts.record_cell(job_id, "first", *cell, {"hits_found": 999})
        assert await receipts.pause_for_resume(job_id, "first", state)
        assert not await receipts.record_cell(job_id, "first", *cell, {"hits_found": 0})
        wins = await asyncio.gather(*(receipts.claim_resume(job_id, "first", name) for name in ("a", "b")))
        assert sum(doc is not None for doc in wins) == 1
        owner = next(doc["owner"] for doc in wins if doc)
        # A second restart happens after the ownership CAS and before hydration.
        assert await receipts.pause_for_resume(job_id, owner, state)
        assert await receipts.claim_resume(job_id, owner, "last")
        assert await receipts.load_resume(job_id, owner) is None
        restored = await receipts.load_resume(job_id, "last")
        assert restored["manifest"] == plan
        assert [c["hits_found"] for c in restored["completed_cells"].values()] == [3]
        assert not await receipts.publish(job_id, owner, {"status": "done"})
    finally:
        client.close()
