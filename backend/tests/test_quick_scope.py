"""Quick Discovery & Analysis: the isolation guarantees, as pure tests.

The feature's one promise that must never break is that a quick search
and a client can never see or touch each other's data. That rests on the
storage scope (backend/database/storage_scope.py) resolving to the right
collection names -- in the request, AND in every task the request starts --
and on the normal names being exactly what they always were. These pin
both, plus the quick API's input rules and the cleanup order.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.database import storage_scope
from backend.database.repositories import analysis_result_repository as results_db
from backend.database.repositories import quick_repository as quick_db


# ------------------------------------------------------------ the scope itself

def test_default_scope_keeps_every_name_unchanged():
    assert storage_scope.current() == ""
    for base in ("profiles", "discovery_coverage", "analysis_results"):
        assert storage_scope.name(base) == base


def test_quick_scope_prefixes_and_resets():
    with storage_scope.use(storage_scope.QUICK):
        assert storage_scope.is_quick()
        assert storage_scope.name("profiles") == "quick_profiles"
    assert storage_scope.name("profiles") == "profiles"


def test_unknown_namespace_is_refused():
    with pytest.raises(ValueError):
        storage_scope.enter("staging")


@pytest.mark.asyncio
async def test_tasks_started_in_quick_scope_keep_it_for_life():
    """A sweep outlives the request that started it. Its tasks must keep
    writing to the quick collections after the scope block has closed --
    and a task started outside must never see the quick scope."""
    gate = asyncio.Event()

    async def later() -> str:
        await gate.wait()
        return storage_scope.name("profiles")

    with storage_scope.use(storage_scope.QUICK):
        quick_task = asyncio.create_task(later())
    normal_task = asyncio.create_task(later())
    gate.set()
    assert await quick_task == "quick_profiles"
    assert await normal_task == "profiles"


@pytest.mark.asyncio
async def test_middleware_scopes_only_quick_paths():
    from backend.api.quick import QuickScopeMiddleware

    seen: dict[str, str] = {}

    async def app(scope, receive, send):
        seen[scope["path"]] = storage_scope.current()

    mw = QuickScopeMiddleware(app)
    for path in ("/quick/discovery/profiles", "/discovery/profiles", "/quickly", "/analysis/jobs"):
        await mw({"type": "http", "path": path}, None, None)
    assert seen == {"/quick/discovery/profiles": "quick", "/discovery/profiles": "",
                    "/quickly": "", "/analysis/jobs": ""}
    assert storage_scope.current() == ""


# ------------------------------------------------ repositories follow the scope

class _Coll:
    def __init__(self, name: str, log: list):
        self.name, self.log = name, log

    async def find_one(self, *a, **k):
        self.log.append(self.name)
        return None


@pytest.mark.asyncio
async def test_repository_reads_the_scoped_collection(monkeypatch):
    log: list[str] = []

    class _DB:
        def __getitem__(self, name):
            return _Coll(name, log)

    monkeypatch.setattr(results_db, "db", lambda: _DB())
    await results_db.get_screenshot("abc")
    with storage_scope.use(storage_scope.QUICK):
        await results_db.get_screenshot("abc")
    # A Quick screenshot also needs a live parent result. No such row exists here.
    assert log == ["analysis_screenshots", "quick_analysis_results"]


def test_quick_sweep_report_is_never_mailed():
    from backend.services import report_service

    with storage_scope.use(storage_scope.QUICK):
        assert report_service.spawn_client_report("quick-abc123") is None


# ------------------------------------------------------------- the quick API

def test_mirror_keeps_everything_but_the_job_starts():
    from fastapi import FastAPI

    from backend.api.quick import mirror_router, router

    def pairs(r):
        # Read the SERVED paths off a real app's schema: this FastAPI keeps
        # included routers lazily, so `router.routes` is not the whole truth.
        app = FastAPI()
        app.include_router(r)
        return {(path, m.upper()) for path, ops in app.openapi()["paths"].items() for m in ops}

    mirrored = pairs(mirror_router)
    assert ("/quick/discovery/profiles", "GET") in mirrored
    assert ("/quick/discovery/profiles/status", "POST") in mirrored
    assert ("/quick/analysis/results", "GET") in mirrored
    # Durable start would resume OUTSIDE the quick scope after a restart.
    assert ("/quick/discovery/jobs", "POST") not in mirrored
    # Replaced by wrappers that check the search and record the job.
    assert ("/quick/analysis/jobs", "POST") not in mirrored
    assert ("/quick/discovery/profiles/analyse", "POST") not in mirrored
    own = pairs(router)
    assert ("/quick/analysis/jobs", "POST") in own
    assert ("/quick/discovery/profiles/analyse", "POST") in own


def test_normal_routers_are_not_modified_by_mirroring():
    from importlib import import_module

    from backend.api import analysis, discovery

    import_module("backend.api.quick")  # Build the mirror before inspecting the originals.

    disc = {(r.path, m) for r in discovery.router.routes for m in r.methods}
    assert ("/discovery/jobs", "POST") in disc
    assert ("/discovery/profiles/analyse", "POST") in disc
    assert ("/analysis/jobs", "POST") in {(r.path, m) for r in analysis.router.routes for m in r.methods}


def test_settings_clean_keywords_and_limits():
    from backend.api.quick import QuickSweepSettings, _settings

    opts = _settings(QuickSweepSettings(
        individual_keywords=["  Jane   Roe ", "jane roe", ""], domain_keywords=["Acme"],
        platform_limits_individual={"twitter": 5, "youtube": 0},
        facebook_tabs=["Pages", "pages"]))
    assert opts["individual_keywords"] == ["Jane Roe"]
    assert opts["platform_limits_individual"] == {"twitter": 5}
    assert opts["facebook_tabs"] == ["pages"]
    assert opts["platforms"] is None


def test_settings_refuse_unknown_facebook_tab():
    from backend.api.quick import QuickSweepSettings, _settings
    from backend.shared.errors import ValidationError

    with pytest.raises(ValidationError):
        _settings(QuickSweepSettings(domain_keywords=["a"], facebook_tabs=["reels"]))


def test_quick_ids_are_recognisable():
    sid = quick_db.new_id()
    assert quick_db.is_quick_id(sid)
    assert not quick_db.is_quick_id("acme-corp")
    assert not quick_db.is_quick_id("quick-")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["analysis", "discovery"])
async def test_job_routes_respect_workspace_and_expiry(kind, monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    from backend.api import analysis, discovery
    from backend.database.repositories import client_repository
    from backend.main import app

    sid = "quick-example"
    get_search = AsyncMock(return_value={"id": sid})
    monkeypatch.setattr(quick_db, "get", get_search)
    monkeypatch.setattr(quick_db, "record_job", AsyncMock())
    # Both kinds of job finish immediately without using external services.
    monkeypatch.setattr(client_repository, "try_get", AsyncMock(return_value=None))
    runner = discovery.discovery_runner
    monkeypatch.setattr(runner, "_client_read", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(runner, "platform_readiness", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(runner, "_alert_failures", lambda job: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        if kind == "analysis":
            body = {"urls": ["https://example.invalid"], "org_id": sid}
            quick_start = await http.post("/quick/analysis/jobs", json=body)
            normal_start = await http.post("/analysis/jobs", json=body)
        else:
            body = {"domain_keywords": ["example"]}
            quick_start = await http.post(f"/quick/searches/{sid}/discovery", json=body)
            normal_start = await http.post("/discovery/jobs", json={**body, "group_id": sid})
        assert quick_start.status_code == normal_start.status_code == 202
        quick_url = quick_start.json()["poll_url"]
        normal_url = normal_start.json()["poll_url"]
        assert quick_url.startswith(f"/quick/{kind}/jobs/")
        assert (await http.get(quick_url)).status_code == (await http.get(normal_url)).status_code == 200
        for cross_scope in (quick_url.removeprefix("/quick"), "/quick" + normal_url):
            assert (await http.get(cross_scope)).status_code == 404
            assert (await http.post(cross_scope + "/cancel")).status_code == 404
        if kind == "analysis":
            monkeypatch.setattr(analysis.analysis_runner, "screenshot", AsyncMock(return_value=b"test"))
            path = "/items/test/screenshot"
            image = await http.get(quick_url + path)
            assert image.content == b"test"
            assert image.headers["cache-control"] == "no-store"
            assert (await http.get(quick_url.removeprefix("/quick") + path)).status_code == 404
        else:
            stored = AsyncMock()
            monkeypatch.setattr(runner, "stored_state", stored)
            assert (await http.get("/quick/discovery/jobs/" + "1" * 32)).status_code == 404
            stored.assert_not_awaited()
        get_search.return_value = None
        assert (await http.get(quick_url)).status_code == 404
        assert (await http.post(quick_url + "/cancel")).status_code == 404


@pytest.mark.asyncio
async def test_quick_profile_filters_and_coverage_read_only_the_live_search(monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    from backend.api import discovery
    from backend.main import app

    sid = "quick-test"
    search = AsyncMock(return_value={"id": sid, "individual_keywords": ["Jane"],
                                     "domain_keywords": ["Brand"]})
    monkeypatch.setattr(quick_db, "get", search)
    find = AsyncMock(return_value=([], 0, {}))
    monkeypatch.setattr(discovery.profiles_db, "find", find)
    for name in ("get", "try_get"):
        monkeypatch.setattr(discovery.clients_db, name, AsyncMock())
    summary = AsyncMock(return_value={"cells": 0, "by_platform": {}, "by_outcome": {}})
    monkeypatch.setattr(discovery.coverage_db, "summary", summary)
    monkeypatch.setattr(discovery.coverage_db, "owed", AsyncMock(return_value=[]))
    unplanned = AsyncMock(return_value=[])
    monkeypatch.setattr(discovery.coverage_db, "unplanned", unplanned)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        profiles = f"/quick/discovery/profiles?group_id={sid}"
        coverage = f"/quick/discovery/coverage/{sid}"
        assert (await http.get(profiles + "&keyword_match_type=individual")).status_code == 200
        assert find.await_args.kwargs["client_keywords"] == {
            "name_keywords": ["Jane"], "domain_keywords": ["Brand"]}
        assert (await http.get(coverage)).status_code == 200
        plans = unplanned.await_args.args[2]
        assert {(p.kw_type, p.search) for p in plans} == {("individual", "Jane"), ("domain", "Brand")}
        search.return_value = None
        assert (await http.get(profiles)).status_code == 404
        assert (await http.get(coverage)).status_code == 404
    find.assert_awaited_once()
    summary.assert_awaited_once()
    discovery.clients_db.get.assert_not_awaited()
    discovery.clients_db.try_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_quick_readings_and_images_expire_with_their_search(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    import httpx

    from backend.main import app

    sid, rid = "quick-example", "saved-reading"
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    search = {"_id": sid, "expires_at": expires}
    row = {"org_id": sid, "id": "item", "url": "https://example.invalid", "platform": "twitter",
           "platform_name": "X", "status": "done", "result_id": rid}
    # Stored shots historically carry only the result ID, bytes and their own expiry.
    image = {"_id": rid, "png": b"saved", "expires_at": expires + timedelta(hours=1)}

    async def find_search(query):
        assert query["_id"] == sid
        return search if expires > query["expires_at"]["$gt"] else None

    collections = {name: AsyncMock() for name in ("quick_searches", "quick_analysis_results",
                                                  "quick_analysis_screenshots", "analysis_screenshots")}
    collections["quick_searches"].find_one.side_effect = find_search
    collections["quick_analysis_results"].find_one.return_value = row
    collections["quick_analysis_screenshots"].find_one.return_value = image
    collections["analysis_screenshots"].find_one.return_value = image
    monkeypatch.setattr(quick_db, "db", lambda: collections)
    monkeypatch.setattr(results_db, "db", lambda: collections)
    monkeypatch.setattr(results_db, "find", AsyncMock(return_value=([row], 1)))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        results = f"/quick/analysis/results?org_id={sid}"
        screenshot = f"/quick/analysis/results/{rid}/screenshot"
        assert (await http.get(results)).json()["items"][0]["result_id"] == rid
        response = await http.get(screenshot)
        assert response.content == image["png"]
        assert response.headers["cache-control"] == "no-store"

        # The search expires now. Its row and image have another hour of their own TTL.
        monkeypatch.setattr(quick_db, "_now", lambda: expires)
        assert (await http.get(results)).status_code == 404
        assert (await http.get(screenshot)).status_code == 404
        collections["quick_analysis_screenshots"].find_one.assert_awaited_once()
        assert (await http.get(results.removeprefix("/quick"))).status_code == 200
        response = await http.get(screenshot.removeprefix("/quick"))
        assert response.content == image["png"]
        assert response.headers["cache-control"] == "private, max-age=60"


# -------------------------------------------------------------------- cleanup

@pytest.mark.asyncio
async def test_remove_stops_jobs_before_deleting_data(monkeypatch):
    from backend.analysis.runner import analysis_runner
    from backend.discovery.runner import discovery_runner
    from backend.services import quick_cleanup

    order: list[str] = []

    async def cancel_d(job_id):
        order.append(f"stop-d:{job_id}")
        return True

    async def cancel_a(job_id):
        order.append(f"stop-a:{job_id}")
        return False

    async def purge(ids):
        order.append(f"purge:{sorted(ids)}")
        return {"profiles": 3}

    async def delete(sid):
        order.append(f"delete:{sid}")
        return True

    monkeypatch.setattr(discovery_runner, "cancel", cancel_d)
    monkeypatch.setattr(analysis_runner, "cancel", cancel_a)
    monkeypatch.setattr(quick_db, "purge_data", purge)
    monkeypatch.setattr(quick_db, "delete", delete)
    out = await quick_cleanup.remove(
        {"id": "quick-1", "discovery_job_ids": ["d1"], "analysis_job_ids": ["a1"]}, why="test")
    assert order == ["stop-d:d1", "stop-a:a1", "purge:['quick-1']", "delete:quick-1"]
    assert out == {"jobs_stopped": 1, "profiles": 3}


@pytest.mark.asyncio
async def test_orphans_read_data_before_live_searches(monkeypatch):
    """Reading live searches first would let one created in between look
    orphaned and lose its first results."""
    calls: list[str] = []

    class _C:
        def __init__(self, name):
            self.name = name

        async def distinct(self, key):
            calls.append(f"distinct:{self.name}")
            return ["quick-a", "quick-b"] if self.name == "quick_profiles" else []

    class _DB:
        def __getitem__(self, name):
            return _C(name)

    async def live():
        calls.append("live")
        return {"quick-a"}

    monkeypatch.setattr(quick_db, "db", lambda: _DB())
    monkeypatch.setattr(quick_db, "live_ids", live)
    assert await quick_db.orphan_groups() == {"quick-b"}
    assert calls[-1] == "live" and all(c.startswith("distinct:") for c in calls[:-1])
