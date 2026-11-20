"""Analysis must never file a non-reading as a result (2026-11-20).

Two ways it did:

  * A PARTIAL visit that read NOTHING -- Instagram's try-again-later page, a
    Threads/TikTok payload that never arrived, a Stop mid-visit -- was mapped
    to status "done", so an unread profile showed as analysed and was scored
    on blanks.
  * A youtu.be short link (always a VIDEO) was collapsed to
    youtube.com/<videoId>, looked up as a channel handle, missed, and filed
    as "no such channel -- may already be taken down".

(The third fix of that day, Instagram leaving the HTTP pre-flight, is pinned
in test_fast_http.py.)
"""

from __future__ import annotations

import pytest

from backend.analysis import runner as R
from backend.platforms.youtube import analysis_engine as YT
from backend.shared.models.row import Row


def _item(platform: str = "instagram", url: str = "https://www.instagram.com/someone/"):
    return R.AnalysisItem(id="i1", raw_url=url, url=url, platform=platform, entity_id="someone")


def _job():
    return R.AnalysisJob(id="j1")


@pytest.mark.asyncio
async def test_a_partial_visit_that_read_nothing_is_an_error_not_done():
    row = Row(url="https://www.instagram.com/someone/", target="x")
    row.status = "PARTIAL"
    row.note("instagram served an error / try-again-later page -- throttled")
    it = _item()
    await R.AnalysisRunner()._populate(_job(), it, row)
    assert it.status == "error"
    assert "no profile data" in it.error
    assert "throttled" in it.comments


@pytest.mark.asyncio
async def test_discovery_data_cannot_make_an_unread_visit_look_done():
    """Judged on the visit itself, before the stored discovery values are
    merged in -- otherwise yesterday's name and follower count would pass a
    throttled visit off as a reading."""
    row = Row(url="https://www.instagram.com/someone/", target="x")
    row.status = "PARTIAL"
    it = _item()
    known = {"display_name": "Some One", "followers": 120, "main_keyword": "x"}
    await R.AnalysisRunner()._populate(_job(), it, row, known)
    assert it.status == "error"


@pytest.mark.asyncio
async def test_a_partial_visit_that_read_something_is_still_done():
    row = Row(url="https://www.instagram.com/someone/", target="x")
    row.status = "PARTIAL"
    row.profile_name = "Some One"
    row.followers = 0          # a real reading: a new account can have 0
    it = _item()
    await R.AnalysisRunner()._populate(_job(), it, row)
    assert it.status == "done"


@pytest.mark.parametrize("url", [
    "https://youtu.be/dQw4w9WgXcQ",
    "youtu.be/dQw4w9WgXcQ",
    "https://www.youtu.be/dQw4w9WgXcQ?t=42",
])
def test_a_youtu_be_short_link_is_not_looked_up_as_a_channel(url):
    assert YT.channel_ref(url) == ("", "")
    assert YT.normalize_url(url).startswith("https://youtu.be/")


@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/@NewGautamAdani", ("handle", "@NewGautamAdani")),
    ("https://m.youtube.com/channel/UCAOnNAx9wF8tkPtKH1a8VUw",
     ("id", "UCAOnNAx9wF8tkPtKH1a8VUw")),
])
def test_real_channel_urls_still_resolve(url, expected):
    assert YT.channel_ref(url) == expected


# ---------------------------------------------------------------------------
# Follow-up fixes, same day: a failure must not replace a good reading, a
# Stop must not save a half-read profile, Telegram's own wait is honoured,
# a re-queued item keeps its seed, and nothing validated vanishes unnamed.
# ---------------------------------------------------------------------------

import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

from backend.database.repositories import analysis_result_repository as RR  # noqa: E402


class _Coll:
    def __init__(self, existing=None):
        self.docs = dict(existing or {})
        self.calls = []

    async def update_one(self, flt, upd, upsert=False):
        self.calls.append(("update_one", flt))
        doc = self.docs.get(flt["_id"])
        ok = doc is not None and all(
            doc.get(k) == v for k, v in flt.items() if k not in ("_id", "expires_at"))
        if ok:
            doc.update(upd.get("$set", {}))
        return SimpleNamespace(matched_count=1 if ok else 0)

    async def replace_one(self, flt, doc, upsert=False):
        self.calls.append(("replace_one", flt))
        self.docs[flt["_id"]] = dict(doc)

    async def delete_one(self, flt):
        self.calls.append(("delete_one", flt))
        self.docs.pop(flt["_id"], None)


def _fake_db(monkeypatch, results, shots):
    monkeypatch.setattr(RR, "db", lambda: {RR.RESULTS: results, RR.SCREENSHOTS: shots})


URL = "https://www.instagram.com/someone/"


@pytest.mark.asyncio
async def test_a_failed_visit_keeps_the_earlier_good_reading(monkeypatch):
    rid = RR.result_id("instagram", URL, "acme")
    results = _Coll({rid: {"_id": rid, "status": "done", "profile_name": "Some One"}})
    shots = _Coll({rid: {"_id": rid}})
    _fake_db(monkeypatch, results, shots)
    await RR.save({"url": URL, "platform": "instagram", "status": "error",
                   "error": "timed out"}, org_id="acme", not_a_reading=True)
    assert results.docs[rid]["status"] == "done"
    assert results.docs[rid]["profile_name"] == "Some One"
    assert results.docs[rid]["last_failed_attempt"]["error"] == "timed out"
    assert rid in shots.docs, "the good reading's screenshot must survive"


@pytest.mark.asyncio
async def test_a_failure_with_nothing_to_keep_is_still_saved(monkeypatch):
    results, shots = _Coll(), _Coll()
    _fake_db(monkeypatch, results, shots)
    rid = await RR.save({"url": URL, "platform": "instagram", "status": "error",
                         "error": "timed out"}, org_id="acme", not_a_reading=True)
    assert results.docs[rid]["status"] == "error"


@pytest.mark.asyncio
async def test_a_new_reading_without_a_screenshot_drops_the_old_one(monkeypatch):
    rid = RR.result_id("instagram", URL, "acme")
    results = _Coll({rid: {"_id": rid, "status": "done"}})
    shots = _Coll({rid: {"_id": rid}})
    _fake_db(monkeypatch, results, shots)
    await RR.save({"url": URL, "platform": "instagram", "status": "done"}, org_id="acme")
    assert rid not in shots.docs


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error,row_status,expect", [
    ("error", "timed out", "ERROR", True),
    ("error", "CHECKPOINT", "CHECKPOINT", True),
    ("error", "GONE", "GONE", False),          # a finding: it may replace
    ("done", "", "OK", False),
])
async def test_settle_says_which_results_are_not_readings(monkeypatch, status, error,
                                                         row_status, expect):
    save = AsyncMock()
    monkeypatch.setattr(R.results_db, "save", save)
    it = _item()
    it.status, it.error, it.row_status = status, error, row_status
    await R.AnalysisRunner()._settle(_job(), it)
    assert save.await_args.kwargs["not_a_reading"] is expect


class _Scraper:
    def __init__(self, row):
        self.row = row

    async def one(self, url, target, feed, known=None):
        return self.row


@pytest.mark.asyncio
async def test_a_visit_cut_short_by_stop_is_not_saved_as_done(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(R.results_db, "save", save)
    row = Row(url=URL, target="x")
    row.status, row.profile_name = "PARTIAL", "Half Read"
    job = _job()
    job.cancel.set()
    it = _item()
    await R.AnalysisRunner()._scrape_one(job, it, _Scraper(row), "instagram", {"id": "s1"})
    assert it.status == "error" and it.row_status == "CANCELLED"
    save.assert_not_awaited()
    assert job.completed == 0


@pytest.mark.asyncio
async def test_telegram_floodwait_rests_the_account_as_long_as_telegram_said(monkeypatch):
    monkeypatch.setattr(R.results_db, "save", AsyncMock())
    failed = AsyncMock()
    monkeypatch.setattr(R.sessions_engine, "mark_session_failed", failed)
    row = Row(url="https://t.me/somechannel", target="x")
    row.status, row.retry_after_s = "CHECKPOINT", 3600.0
    row.note("A wait of 3600 seconds is required")
    it = _item("telegram", "https://t.me/somechannel")
    fatal = await R.AnalysisRunner()._scrape_one(
        _job(), it, _Scraper(row), "telegram", {"id": "tg1"})
    assert fatal is True
    until = failed.await_args.kwargs["rate_limited_until"]
    assert abs(until - (time.time() + 3600)) < 30


@pytest.mark.asyncio
async def test_a_requeued_item_keeps_its_discovery_seed():
    job = _job()
    seed = {"main_keyword": "Acme Corp", "display_name": "Acme"}
    job.seed_by_url["https://www.tiktok.com/@acme/video/1"] = seed
    it = _item("tiktok", "https://www.tiktok.com/@acme/video/1")
    row = Row(url=it.url, target="x")
    row.status, row.canonical_url = "CHECKPOINT", "https://www.tiktok.com/@acme"
    await R.AnalysisRunner()._populate(job, it, row, seed)
    assert it.url == "https://www.tiktok.com/@acme"
    assert job.seed_by_url[it.url] is seed


@pytest.mark.parametrize("platform", ["tiktok", "threads"])
def test_a_post_link_and_its_profile_are_one_account(platform):
    host = "www.tiktok.com" if platform == "tiktok" else "www.threads.com"
    a = R._dedupe_key(platform, f"https://{host}/@Acme")
    b = R._dedupe_key(platform, f"https://{host}/@acme/video/123")
    assert a == b


@pytest.mark.asyncio
async def test_a_validated_profile_with_no_url_is_named_not_dropped(monkeypatch):
    from backend.api import discovery as D

    docs = [{"id": "p1", "status": "approved", "url": "https://x.com/acme", "platform": "twitter"},
            {"id": "p2", "status": "approved", "url": "", "platform": "twitter"}]
    monkeypatch.setattr(D.profiles_db, "get_by_ids", AsyncMock(return_value=docs))
    started = AsyncMock(return_value=(SimpleNamespace(id="j", status="queued", total=1), []))
    monkeypatch.setattr(D.analysis_runner, "start", started)
    res = await D.analyse_validated(D.AnalyseValidated(group_id="acme", ids=["p1", "p2"]))
    assert started.await_args.args[0] == ["https://x.com/acme"]
    assert any("no URL" in s.reason and "p2" in s.value for s in res.skipped)
