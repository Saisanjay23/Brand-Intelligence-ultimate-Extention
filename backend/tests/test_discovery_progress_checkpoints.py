"""Fast progress updates share writes while important state changes remain durable."""
import asyncio

import pytest

from backend.database.repositories import discovery_job_repository as receipts
from backend.discovery import runner as discovery


@pytest.fixture
def progress(monkeypatch):
    runner = discovery.DiscoveryRunner()
    job = discovery.DiscoveryJob(id="fixture", group_id="sample", keyword_plan=[], durable=True,
                                 status=discovery.RUNNING)
    writes = asyncio.Queue()

    async def publish(job_id, owner, state):
        assert job_id == job.id
        writes.put_nowait(state)
        return True

    monkeypatch.setattr(receipts, "publish", publish)
    return runner, job, writes


@pytest.mark.asyncio
async def test_background_progress_writes_latest_counts_even_if_updates_stop(progress, monkeypatch):
    runner, job, writes = progress
    monkeypatch.setattr(discovery, "_PROGRESS_CHECKPOINT_INTERVAL_S", 0.2)
    await runner._checkpoint(job, background=True)
    assert (await asyncio.wait_for(writes.get(), 2))["found"] == 0

    for found in range(1, 8):
        job.found = found
        await runner._checkpoint(job, background=True)
        await asyncio.sleep(0)  # Let a ready writer run between completions.

    # With no further activity, a single trailing write still saves the whole burst.
    assert (await asyncio.wait_for(writes.get(), 2))["found"] == 7
    assert writes.empty()


@pytest.mark.asyncio
async def test_cancellation_wakes_scheduled_progress_before_acknowledgement(progress, monkeypatch):
    runner, job, writes = progress
    monkeypatch.setattr(discovery, "_PROGRESS_CHECKPOINT_INTERVAL_S", 30)
    await runner._store.put(job)
    await runner._checkpoint(job, background=True)
    assert not (await asyncio.wait_for(writes.get(), 2))["cancel_requested"]
    job.found = 3
    await runner._checkpoint(job, background=True)
    await asyncio.sleep(0)

    assert await asyncio.wait_for(runner.cancel(job.id), 2)
    state = writes.get_nowait()
    assert (state["found"], state["cancel_requested"]) == (3, True)
    assert writes.empty()


@pytest.mark.asyncio
async def test_finished_search_and_settled_images_both_bypass_the_progress_delay(progress, monkeypatch):
    runner, job, writes = progress
    monkeypatch.setattr(discovery, "_PROGRESS_CHECKPOINT_INTERVAL_S", 30)
    await runner._checkpoint(job, background=True)
    assert (await asyncio.wait_for(writes.get(), 2))["status"] == discovery.RUNNING
    job.found = 5
    await runner._checkpoint(job, background=True)
    await asyncio.sleep(0)

    job.status = discovery.DONE
    job.avatars_settling = True
    await runner._checkpoint(job, background=True)
    searching_finished = await asyncio.wait_for(writes.get(), 2)
    assert (searching_finished["status"], searching_finished["found"], searching_finished["avatars_settling"]) == (
        discovery.DONE, 5, True)

    job.avatars_settling = False
    await asyncio.wait_for(runner._checkpoint(job), 2)
    assert writes.get_nowait()["avatars_settling"] is False
    await runner._checkpoint(job)
    assert writes.empty()


@pytest.mark.asyncio
async def test_terminal_write_follows_in_flight_progress_and_finishes_before_ack(progress, monkeypatch):
    runner, job, writes = progress
    monkeypatch.setattr(discovery, "_PROGRESS_CHECKPOINT_INTERVAL_S", 30)
    progress_started, finish_progress = asyncio.Event(), asyncio.Event()
    original_publish = receipts.publish

    async def slow_publish(job_id, owner, state):
        if state["status"] == discovery.RUNNING:
            progress_started.set()
            await finish_progress.wait()
        return await original_publish(job_id, owner, state)

    monkeypatch.setattr(receipts, "publish", slow_publish)
    await runner._checkpoint(job, background=True)
    await asyncio.wait_for(progress_started.wait(), 2)
    job.status = discovery.FAILED
    saved = asyncio.create_task(runner._checkpoint(job))
    try:
        await asyncio.sleep(0)
        assert not saved.done()
        assert writes.empty()
    finally:
        finish_progress.set()
    await asyncio.wait_for(saved, 2)
    assert [writes.get_nowait()["status"], writes.get_nowait()["status"]] == [
        discovery.RUNNING, discovery.FAILED]
    assert writes.empty()
