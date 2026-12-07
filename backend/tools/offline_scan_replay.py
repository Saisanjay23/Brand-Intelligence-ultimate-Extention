"""Replay the shared discovery, coverage and image paths without platform access.

Run this same file against each checkout with --source and --mongod. It starts
a private loopback-only MongoDB in a temporary directory. Search responses and
image HTTP responses are fixtures; database, image hashing and storage are real.
"""

import argparse
import asyncio
import base64
import hashlib
import importlib.util
import io
import json
import logging
import multiprocessing
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from PIL import Image
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure


@contextmanager
def private_mongo(binary, directory):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    uri = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    cmd = [binary, "--dbpath", str(directory), "--bind_ip", "127.0.0.1",
           "--port", str(port), "--logpath", str(directory / "mongo.log")]
    process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        with MongoClient(uri, serverSelectionTimeoutMS=10000) as client:
            # Check the PID before allowing the application to use this port.
            if client.admin.command("serverStatus")["pid"] != process.pid:
                raise RuntimeError("Private database did not acquire its port")
            try:
                yield uri
            finally:
                try:
                    client.admin.command("shutdown", force=True, timeoutSecs=0)
                except ConnectionFailure:
                    pass
    finally:
        if process.poll() is None:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


HOSTS = {
    "instagram": "cdninstagram.com", "facebook": "fbcdn.net", "twitter": "twimg.com",
    "youtube": "ggpht.com", "threads": "fbcdn.net", "tiktok": "tiktokcdn.com",
    "telegram": "telegram.org",
}
TERMS = tuple(f"sample{i}" for i in range(5))
CLIENT = "offline-fixture"


def make_png(key):
    # A reproducible photo fixture with distinct bytes and perceptual hashes.
    raw = hashlib.shake_256(key.encode()).digest(32 * 32 * 3)
    stream = io.BytesIO()
    Image.frombytes("RGB", (32, 32), raw).save(stream, format="PNG")
    return stream.getvalue()


class Workload:
    def __init__(self):
        self.calls = Counter()
        self.recovered = False
        self.rows = {}
        self.images = {}
        self.expected = {}
        for platform, suffix in HOSTS.items():
            for term in TERMS:
                rows = []
                for i in range(3):
                    # Two different profiles in this search share an exact URL.
                    asset = f"{platform}-{term}-{min(i, 1)}"
                    png = make_png(asset)
                    host = "limited" if term == TERMS[0] and i == 0 else "healthy"
                    image = f"https://{host}-{platform}.{suffix}/{asset}.png"
                    if platform == "telegram":
                        image = "data:image/png;base64," + base64.b64encode(png).decode()
                    self.images[image] = png
                    entity = f"{platform}-{term}-{i}"
                    url = f"https://profiles.invalid/{entity}"
                    rows.append(dict(url=url, entity_id=entity, display_name=entity,
                                     keyword=term, profile_image_url=image))
                    self.expected[url] = hashlib.sha256(png).hexdigest()
                self.rows[platform, term] = rows

    async def image_response(self, url):
        data = self.images[url]  # Unknown requests must never reach a live host.
        self.calls["images"] += 1
        await asyncio.sleep(0.004)
        if not self.recovered and urlsplit(url).hostname.startswith("limited-"):
            self.calls["rate_limited"] += 1
            return SimpleNamespace(status=429, location="", content_type="", body=b"", retry_after="1")
        return SimpleNamespace(status=200, location="", content_type="image/png", body=data, retry_after="")

    async def search(self, platform, tab, term, job_id="fixture"):
        from backend.database.repositories import coverage_repository as coverage
        from backend.database.repositories import profile_repository as profiles
        from backend.services import avatar_cache

        self.calls["searches"] += 1
        await asyncio.sleep(0.004)
        rows = self.rows[platform, term]
        saved, new = await profiles.save_many(CLIENT, platform, profiles.PHASE_DISCOVERY, rows)
        assert saved == len(rows)
        await coverage.record(CLIENT, job_id, platform, tab, "individual", term,
                              "satisfied", "exhausted", found=saved)
        await avatar_cache.cache_for_profiles(CLIENT, platform, rows)
        return saved, new

    @asynccontextmanager
    async def click_api(self, runner, tabs, *, stop_after_two=False):
        """Keep the HTTP and durability paths real; only the platform workers are fixtures."""
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from httpx import ASGITransport, AsyncClient
        from backend.api import discovery
        from backend.database.repositories import coverage_repository as coverage
        from backend.discovery.runner import CompletedSweep
        from backend.shared.errors import DomainError

        app = FastAPI()
        app.include_router(discovery.router)

        @app.exception_handler(DomainError)
        async def domain_error(request, error):
            return JSONResponse({"detail": error.message}, status_code=error.status_code)

        workers = {platform: asyncio.Lock() for platform in HOSTS}
        searched = {}
        paused = set()
        all_paused = asyncio.Event()
        self.recovered = True  # All image fixtures are available for this scenario.

        async def sweep(job, platform, *_limits):
            async with workers[platform]:
                if hasattr(runner, "_prepare_platform_queue"):
                    queue = await runner._prepare_platform_queue(job, platform, tabs[platform])
                    cells = [(item.keyword, item.kw_type, tab) for item in queue
                             for tab in item.tabs or tabs[platform]]
                else:
                    await coverage.plan(CLIENT, job.id, platform, tabs[platform], job.keyword_plan, fresh=True)
                    cells = [(item.search, item.kw_type, tab) for item in job.keyword_plan
                             for tab in tabs[platform]]
                progress = job.platforms[platform]
                for term, kw_type, tab in cells:
                    if stop_after_two and term == TERMS[2]:
                        paused.add(platform)
                        if paused == set(HOSTS):
                            all_paused.set()
                        # The parent kills this process with every platform at a
                        # known boundary, without running runner cleanup.
                        await asyncio.Future()
                    counts = searched.setdefault(job.id, Counter())
                    counts[platform, tab, term] += 1
                    saved, new = await self.search(platform, tab, term, job.id)
                    progress.keywords_done += 1
                    progress.found += saved
                    progress.new += new
                    job.found += saved
                    job.new += new
                    record = CompletedSweep(platform, progress.display_name, term, tab, 0.004,
                                            saved, new, "2026-01-01T00:00:00+00:00", stopped="exhausted")
                    if hasattr(runner, "_settle_cell"):
                        await runner._settle_cell(job, kw_type, record)
                    checkpoint = getattr(runner, "_checkpoint", None)
                    if checkpoint is not None:
                        await checkpoint(job, background=True)
                progress.status = "done"

        with patch.object(discovery, "discovery_runner", runner), \
             patch.object(runner, "_sweep_platform", sweep), \
             patch.object(runner, "_maybe_report", AsyncMock()), \
             patch.object(runner, "_alert_failures"), \
             patch.object(runner, "platform_readiness", AsyncMock(return_value=(list(HOSTS), {}))):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
                yield client, searched, all_paused

    @staticmethod
    async def post_click(client, key):
        body = dict(group_id=CLIENT, individual_keywords=list(TERMS), platforms=list(HOSTS),
                    facebook_tabs=["people"])
        return await client.post("/discovery/jobs", json=body, headers={"Idempotency-Key": key})

    async def submit(self, client, key, copies):
        responses = await asyncio.gather(*(self.post_click(client, key) for _ in range(copies)))
        for response in responses:
            assert response.status_code == 202, response.text
        return {response.json()["job_id"] for response in responses}

    async def lost_ack_click(self, runner, tabs):
        from pymongo.errors import AutoReconnect
        from backend.database.repositories import discovery_job_repository as receipts

        publish = receipts.publish
        lost = []

        async def lose_ack(job_id, *args, **kwargs):
            assert await publish(job_id, *args, **kwargs) and kwargs.get("manifest")
            lost.append(job_id)
            raise AutoReconnect("fixture lost the committed admission acknowledgement")

        full = Counter((p, tab, term) for p in HOSTS for tab in tabs[p] for term in TERMS)
        async with self.click_api(runner, tabs) as (client, searched, _):
            with patch.object(receipts, "publish", lose_ack):
                assert (await self.post_click(client, "first-click")).status_code == 503
            original_id, = lost
            assert not searched and await runner.get(original_id) is None
            assert await self.submit(client, "first-click", 3) == {original_id}
            job = await runner.get(original_id)
            if job and job.task:
                await job.task
            state = (await client.get(f"/discovery/jobs/{original_id}")).json()
            assert state["status"] in {"done", "failed"}
            completed = state["status"] == "done"
            assert searched.get(original_id, Counter()) == (full if completed else Counter())
            assert state["completed"] == (len(full) if completed else 0)
            original_images = self.calls["images"]
            verify_start = time.perf_counter()
            original = await self.verify_evidence(tabs, full if completed else {})
            verification_seconds = time.perf_counter() - verify_start
            fresh_id, = await self.submit(client, "second-click", 1)
            assert fresh_id != original_id
            fresh = await runner.get(fresh_id)
            await fresh.task
            assert fresh.status == "done" and searched[fresh_id] == full
            self.calls.update(original_completed=int(completed), same_job_reused=1,
                              original_searches=state["completed"], original_images=original_images,
                              fresh_searches=len(full), fresh_images=self.calls["images"]-original_images,
                              original_profiles=original["profiles"], original_verified_images=original["verified_images"],
                              start_posts=5)
            return verification_seconds

    async def replay_clicks(self, runner, tabs, deliveries, restart_phase=None, original_id=None):
        expected = Counter((p, tab, term) for p in HOSTS for tab in tabs[p] for term in TERMS)
        async with self.click_api(runner, tabs) as (client, searched, _):
            async def click(key, copies):
                ids = await self.submit(client, key, copies)
                if restart_phase is None:
                    jobs = [await runner.get(jid) for jid in ids]
                    await asyncio.gather(*(job.task for job in jobs))
                    assert all(job.status == "done" and searched[job.id] == expected for job in jobs)
                    return ids
                for jid in ids:
                    # A finished job restored from storage needs no local task.
                    job = await runner.get(jid)
                    if job is not None and job.task is not None:
                        await job.task
                    if jid in searched:
                        assert searched[jid] == expected
                    else:
                        assert jid == original_id and restart_phase == "retry"
                    poll = await client.get(f"/discovery/jobs/{jid}")
                    assert poll.status_code == 200, poll.text
                    state = poll.json()
                    assert state["job_id"] == jid and state["status"] == "done", state
                    assert len(state["platforms"]) == len(HOSTS)
                    assert all(p["status"] == "done" and p["keywords_done"] == len(TERMS)
                               for p in state["platforms"]), state
                return ids

            if restart_phase == "retry":
                poll = await client.get(f"/discovery/jobs/{original_id}")
                assert poll.status_code in (200, 404), poll.text
                self.calls["original_pollable_after_restart"] = int(poll.status_code == 200)
                if poll.is_success:
                    state = poll.json()
                    assert state["job_id"] == original_id and state["status"] == "done", state
                    assert state["completed"] == state["total"] == len(expected), state
            first = await click("first-click", deliveries)
            self.calls["first_click_jobs"] = len(first)
            if restart_phase == "start":
                return first.pop()
            if restart_phase == "retry":
                self.calls["reused_after_restart"] = int(first == {original_id})
                self.calls["restart_retry_searches"] = self.calls["searches"]
                self.calls["restart_retry_images"] = self.calls["images"]
            fresh = await click("second-click", 1)
            assert first.isdisjoint(fresh) and len(fresh) == 1
            assert original_id not in fresh
            self.calls["distinct_jobs"] = len(first | fresh)
            self.calls["start_posts"] = deliveries + 1

    async def verify_evidence(self, tabs, subset=None):
        from backend.database.connection import db
        from backend.database.repositories import avatar_repository as avatars
        from backend.database.repositories import coverage_repository as coverage
        from backend.database.repositories import profile_repository as profiles

        cells = [
            (d["platform"], d["tab"], d["search"], d["outcome"])
            async for d in db()[coverage.COVERAGE].find({})]
        expected_cells = {(p, tab, term, "satisfied")
                          for p in HOSTS for tab in tabs[p] for term in TERMS}
        if subset is not None:
            expected_cells = {(p, tab, term, "satisfied") for p, tab, term in subset}
            cells = [c for c in cells if c[3] == "satisfied"]
        assert set(cells) == expected_cells and len(cells) == len(expected_cells)
        if len(expected_cells) == len(HOSTS) * len(TERMS):
            assert not await coverage.owed(CLIENT)
        records = []
        for_profile = {row["url"]: row for p, _, term, _ in expected_cells for row in self.rows[p, term]}
        expected_images = {self.expected[url] for url in for_profile}
        async for doc in db()[profiles.PROFILES].find({}):
            url = doc["url"]
            sha = doc["avatar_sha"]
            assert sha == self.expected[url]
            assert doc["entity_id"] == for_profile[url]["entity_id"]
            assert doc["display_name"] == for_profile[url]["display_name"]
            assert for_profile[url]["keyword"] in doc["keywords"]
            assert doc["avatar_phash"] and doc["avatar_dhash"]
            records.append((url, sha, doc["entity_id"], doc["display_name"], doc["keywords"],
                            doc["avatar_phash"], doc["avatar_dhash"], doc.get("has_logo")))
        assert len(records) == len(for_profile)
        for sha in expected_images:
            data, mime = await avatars.read(sha)
            assert mime == "image/png" and hashlib.sha256(data).hexdigest() == sha
        digest = hashlib.sha256(json.dumps([sorted(cells), sorted(records)]).encode()).hexdigest()
        return dict(cells=len(cells), profiles=len(records), verified_images=len(expected_images),
                    evidence_digest=digest)

    async def interrupted_click(self, runner, tabs, first=None, pipe=None):
        """Stop at a known committed boundary, then audit the original job before clicking again."""
        full = Counter((p, tab, term) for p in HOSTS for tab in tabs[p] for term in TERMS)
        prefix = Counter({cell: 1 for cell in full if cell[2] in TERMS[:2]})
        async with self.click_api(runner, tabs, stop_after_two=pipe is not None) as (client, searched, paused):
            start = time.perf_counter()
            if pipe is not None:
                (original_id,) = await self.submit(client, "first-click", 1)
                await asyncio.wait_for(paused.wait(), 45)
                elapsed = time.perf_counter() - start
                assert searched[original_id] == prefix
                evidence = await self.verify_evidence(tabs, prefix)
                assert (evidence["cells"], evidence["profiles"], evidence["verified_images"]) == (14, 42, 28)
                pipe.send(dict(job_id=original_id, seconds=elapsed, **self.calls,
                               completed=sorted(searched[original_id])))
                await asyncio.Future()  # Only the parent process can continue this replay.

            original_id = first["job_id"]
            assert (await client.get(f"/discovery/jobs/{original_id}")).status_code == 200
            # Concurrent redeliveries go through the same HTTP path as a transport retry.
            replay_ids = await self.submit(client, "first-click", 3)
            assert replay_ids == {original_id}
            local = await runner.get(original_id)
            if local and local.task:
                await local.task
            poll = await client.get(f"/discovery/jobs/{original_id}")
            assert poll.status_code == 200, poll.text
            state = poll.json()
            replayed = searched.get(original_id, Counter())
            previous = Counter(tuple(cell) for cell in first["completed"])
            finished = state["status"] == "done"
            if hasattr(runner, "_prepare_platform_queue"):
                assert finished, state
                assert replayed == full - previous
                assert state["total"] == state["completed"] == len(full)
                assert state["found"] == state["new"] == 105
            else:
                # Pre-resume behavior: the retry returns the interrupted job as failed.
                assert state["status"] == "failed" and not replayed, state
            assert previous == prefix and not (previous & replayed)
            resumed_searches, resumed_images = self.calls["searches"], self.calls["images"]
            verify_start = time.perf_counter()
            original_evidence = await self.verify_evidence(tabs, previous + replayed)
            verification_seconds = time.perf_counter() - verify_start
            (fresh_id,) = await self.submit(client, "second-click", 1)
            assert fresh_id != original_id
            fresh = await runner.get(fresh_id)
            await fresh.task
            assert fresh.status == "done" and searched[fresh_id] == full
            return dict(
                seconds=round(first["seconds"] + time.perf_counter() - start - verification_seconds, 4),
                start_posts=5, same_job_reused=1, fresh_distinct_job=1,
                before_interrupt_searches=first["searches"], before_interrupt_images=first["images"],
                resumed_searches=resumed_searches, resumed_images=resumed_images,
                repeated_original_searches=sum((previous & replayed).values()),
                fresh_searches=self.calls["searches"]-resumed_searches, fresh_images=self.calls["images"]-resumed_images,
                original_status=state["status"], original_cells=original_evidence["cells"],
                original_profiles=original_evidence["profiles"], original_verified_images=original_evidence["verified_images"],
                original_digest=original_evidence["evidence_digest"],
                searches=first["searches"]+self.calls["searches"], images=first["images"]+self.calls["images"],
            )

    async def run(self, repetition, scenario, restart_phase=None, original_id=None, *, first=None, pipe=None):
        from backend.config.settings import settings
        from backend.database.connection import db
        from backend.database.repositories import avatar_repository as avatars
        from backend.database.repositories import coverage_repository as coverage
        from backend.database.repositories import profile_repository as profiles
        from backend.discovery.runner import DiscoveryRunner, tabs_for
        from backend.platforms.registry import PLATFORMS
        from backend.services import avatar_cache
        from backend.shared import imagefetch

        assert set(PLATFORMS) == set(HOSTS), "Supply fixtures for every registered platform"
        settings.mongo_db_name = f"offline_replay_{repetition}"
        avatars._bucket = None
        await profiles.ensure_indexes()
        await coverage.ensure_indexes()
        runner = DiscoveryRunner()
        if importlib.util.find_spec("backend.database.repositories.discovery_job_repository"):
            from backend.database.repositories import discovery_job_repository
            await discovery_job_repository.ensure_indexes()
            if restart_phase == "retry":
                await runner.recover_interrupted()
        plan = runner._plans_from(None, list(TERMS), [])
        tabs = {p: tabs_for(p, ["people"]) for p in HOSTS}

        async def first_pass(p):
            await coverage.plan(CLIENT, "initial", p, tabs[p], plan, fresh=True)
            for term in TERMS[:-1]:
                await self.search(p, tabs[p][0], term)

        async def resume(p, job):
            queue = await runner._queue_for(job, p, tabs[p])
            for item in queue:
                for tab in item.tabs:
                    await self.search(p, tab, item.keyword)
            missing = [d async for d in db()[profiles.PROFILES].find(
                {"client_id": CLIENT, "platform": p, "avatar_sha": {"$in": [None, ""]}})]
            if missing:
                await avatar_cache.cache_for_profiles(CLIENT, p, missing)

        # No platform adapter, HTTP client or account session runs in this replay.
        skipped = dict.fromkeys(HOSTS, "fixture temporarily unavailable")
        first_job_id = None
        with patch.object(imagefetch.fast_http, "available", return_value=False), \
             patch.object(imagefetch, "_hop_aiohttp", self.image_response), \
             patch.object(runner, "platform_readiness", AsyncMock(return_value=([], skipped))):
            start = time.perf_counter()
            verification_seconds = 0.0
            if scenario == "scan":
                await asyncio.gather(*(first_pass(p) for p in HOSTS))
                job, unavailable = await runner.start(CLIENT, list(TERMS), [], list(HOSTS),
                                                      facebook_tabs=["people"], only_owed=True,
                                                      notify_failures=False)
                assert set(unavailable) == set(HOSTS)
                await asyncio.sleep(1.05)
                self.recovered = True
                await asyncio.gather(*(resume(p, job) for p in HOSTS))
            elif scenario == "interrupted":
                metrics = await self.interrupted_click(runner, tabs, first, pipe)
            elif scenario == "lost-ack":
                verification_seconds = await self.lost_ack_click(runner, tabs)
            else:
                first_job_id = await self.replay_clicks(runner, tabs, 3 if scenario == "retried-click" else 1,
                                                        restart_phase, original_id)
            elapsed = time.perf_counter() - start - verification_seconds

        evidence = await self.verify_evidence(tabs)
        if scenario == "interrupted":
            return {**metrics, **evidence}
        result = dict(seconds=round(elapsed, 4), **self.calls, **evidence)
        if restart_phase == "start":
            result["original_id"] = first_job_id
        return result


def restart_worker(source, repetition, phase, original_id=None, scenario="restart", first=None, pipe=None):
    # Each side of the restart imports the requested checkout in its own interpreter.
    sys.path.insert(0, str(source))
    logging.disable(logging.CRITICAL)
    from backend.database import connection

    async def run():
        try:
            return await Workload().run(repetition, scenario, phase, original_id, first=first, pipe=pipe)
        finally:
            await connection.close()
    return asyncio.run(run())


def replay_restart(source, repetition):
    # MongoDB and the result data outlive both processes. The HTTP app, runner and
    # every in-memory request/job index from the first process are gone at retry.
    def stage(phase, original_id=None):
        with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
            return pool.submit(restart_worker, source, repetition, phase, original_id).result()

    first = stage("start")
    result = stage("retry", first["original_id"])
    assert first["evidence_digest"] == result["evidence_digest"]
    for counter in ("searches", "images"):
        result[counter] = result.get(counter, 0) + first.get(counter, 0)
    result["start_posts"] += 1
    result["distinct_jobs"] += 1 - result["reused_after_restart"]
    # Same timer as other scenarios: scan work and HTTP calls. Interpreter and
    # database startup, fixed fixture generation and offline assertions are excluded.
    result["seconds"] = round(first["seconds"] + result["seconds"], 4)
    return result


def replay_interruption(source, repetition):
    """Kill an isolated fixture process with 14 searches committed, then start a new server."""
    ctx = multiprocessing.get_context("spawn")
    read, write = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=restart_worker,
                         args=(source, repetition, "interrupt", None, "interrupted", None, write))
    worker.start()
    write.close()
    try:
        if not read.poll(90):
            raise RuntimeError("Fixture worker did not reach its interruption boundary")
        first = read.recv()
    finally:
        read.close()
        if worker.is_alive():
            worker.terminate()
        worker.join(10)
        if worker.is_alive():
            worker.kill()
            worker.join()
    with ProcessPoolExecutor(max_workers=1, mp_context=ctx) as pool:
        return pool.submit(restart_worker, source, repetition, "retry", first["job_id"],
                           "interrupted", first).result()


async def measure(repetitions, scenario, source):
    from backend.database import connection

    try:
        if scenario in {"restart", "interrupted"}:
            replay = replay_restart if scenario == "restart" else replay_interruption
            replay(source, 0)
            runs = [replay(source, i + 1) for i in range(repetitions)]
        else:
            await Workload().run(0, scenario)  # Warm library imports and the database engine.
            runs = [await Workload().run(i + 1, scenario) for i in range(repetitions)]
        assert all({k: v for k, v in r.items() if k != "seconds"} ==
                   {k: v for k, v in runs[0].items() if k != "seconds"} for r in runs)
        return dict(scenario=scenario, runs=runs, median_seconds=statistics.median(r["seconds"] for r in runs))
    finally:
        await connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--mongod", default="mongod")
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--scenario", choices=("scan", "fresh-clicks", "retried-click", "restart", "interrupted", "lost-ack"), default="scan")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("at least one measured run is required")
    source = args.source.resolve(strict=True)
    if not (source / "backend" / "discovery" / "runner.py").is_file():
        parser.error("--source must name a project checkout containing backend/discovery/runner.py")
    sys.path.insert(0, str(source))
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(prefix="offline-scan-") as temp:
        with private_mongo(args.mongod, Path(temp)) as uri:
            os.environ.update(ENV="staging", MONGO_URI=uri, LOG_PATH=temp)
            result = asyncio.run(measure(args.repetitions, args.scenario, source))
    output = json.dumps(result, indent=2)
    print(output)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
