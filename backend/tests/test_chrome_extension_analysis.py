"""X analysis in the analyst's own Chrome, through the Brand-Intel extension.

What is proved here, with a simulated extension and no browser:
  * X's new web client ("x-web", seen live 2026-12-10) is read: the profile,
    its posts, its replies and its About panel arrive embedded in the page
    HTML instead of as GraphQL calls, dates as `created_at_ms`;
  * the REAL, unchanged X analysis engine reads a profile end to end on an
    extension tab from those embedded answers;
  * the analysis runner, for a platform set to the extension, claims NO
    pooled account, never marks one failed, and -- with one Chrome login and
    nothing to fail over to -- stops loudly, keeping every URL owed, when the
    extension is gone or that login is stopped.

What is NOT proved here: X's live pages. Checked live separately.
"""

from __future__ import annotations

from types import SimpleNamespace

import asyncio
import json

import pytest

from backend.analysis import runner as R
from backend.config.settings import settings
from backend.extension.bridge import Bridge
from backend.extension.page import ExtensionContext
from backend.platforms.scan_options import ScanOptions
from backend.platforms.twitter import analysis_engine as XA
from backend.platforms.twitter import discovery_engine as XD
from backend.shared.models.row import Row
from backend.tests.test_chrome_extension import FakeExtension, _fast_sleep

HANDLE = "acme_one"
UID = "4242"
MAY_15 = 1778838643000          # 2026-05-15 (UTC), as x-web sends it
JOINED = 1526043101925          # 2018-05-11


# ------------------------------------------------------------ x-web pages

def _user(handle=HANDLE, uid=UID, full=True):
    result = {"__typename": "User", "core": {"name": "Acme One", "screen_name": handle,
                                             "created_at_ms": JOINED},
              "avatar": {"image_url": "https://pbs.twimg.com/profile_images/1/a_normal.jpg"}}
    if full:
        result.update({"relationship_counts": {"followers": 999, "following": 295},
                       "tweet_counts": {"tweets": 1154},
                       "location": {"location": "Singapore"},
                       "profile_bio": {"description": "Acme official"},
                       "privacy": {"protected": False}})
    return {"id": "VXNlcl", "rest_id": uid, "result": result}


def _tweet(tid, ms, author=HANDLE, uid=UID, **extra):
    return {"__typename": "Tweet", "rest_id": tid,
            "core": {"user_results": {"rest_id": uid, "result": {
                "__typename": "User", "core": {"screen_name": author}}}},
            "details": {"created_at_ms": ms, "full_text": "hello"},
            "legacy": {"conversation_id_str": tid, "entities": {}, "lang": "en"}, **extra}


def _profile_answer(tweets=(), full=True):
    entries = [{"entry_id": f"profile-originals-{t['rest_id']}", "content": {
        "__typename": "TimelineTimelineItem", "content": {"tweet_results": {"result": t}}}}
        for t in tweets]
    user = _user(full=full)
    user["result"]["timeline"] = {"timeline": {"instructions": [
        {"__typename": "TimelineAddEntries", "entries": entries}]}}
    return {"data": {"user_result_by_screen_name": user}}


def _page(*answers):
    """An x-web page: each query answer a JS string literal in a script, the
    shape the live pages carry (`$R[n]={kind:"Result.Ok",value:"{...}"}`).
    The signed-in viewer is always embedded too, as live."""
    viewer = {"data": {"viewer": {"user_results": _user("the_analyst", "1")}}}
    parts = [f'$R[{n}]={{kind:"Result.Ok",value:{json.dumps(json.dumps(a))}}}'
             for n, a in enumerate((viewer,) + answers)]
    return "<html><script>" + ";".join(parts) + "</script></html>"


# ------------------------------------------------------------ parsers

class TestXWebShapesAreRead:
    def test_join_date_in_milliseconds(self):
        assert XD.parse_created(JOINED) == "2018-05-11"
        assert XD.parse_created(str(JOINED)) == "2018-05-11"
        assert XD.parse_created("Wed Jun 01 12:00:00 +0000 2016") == "2016-06-01"
        assert XD.parse_created(0) == ""

    def test_latest_post_reads_details_created_at_ms(self):
        blob = _profile_answer([_tweet("1", MAY_15), _tweet("2", MAY_15 - 86400000 * 30)])
        assert XD.latest_post(blob, HANDLE, UID) == "2026-05-15"

    def test_someone_elses_post_and_a_repost_are_not_this_accounts_activity(self):
        blob = _profile_answer([
            _tweet("1", MAY_15 - 86400000 * 60),
            _tweet("2", MAY_15, author="someone_else", uid="999"),
            _tweet("3", MAY_15, retweeted_status_result={"result": {}}),
        ])
        assert XD.latest_post(blob, HANDLE, UID) == "2026-03-16"
        assert XD.latest_repost(blob, HANDLE, UID) == "2026-05-15"

    def test_rest_id_beside_result_is_kept(self):
        u = next(XD.iter_users(_profile_answer()))
        assert (u.handle, u.entity_id, u.followers, u.created_iso) == (
            HANDLE, UID, 999, "2018-05-11")

    def test_embedded_answers_are_decoded_and_the_viewer_is_left_out_of_search(self):
        search = {"data": {"search_by_raw_query": {"search_timeline": {"timeline": {
            "instructions": [{"__typename": "TimelineAddEntries", "entries": [
                {"content": {"content": {"user_results": _user()}}},
                {"content": {"__typename": "TimelineTimelineCursor",
                             "cursor_type": "Bottom", "value": "C1"}}]}]}}}}}
        html = _page(search)
        assert len(list(XD.ssr_blobs(html))) == 2            # viewer + search
        blobs = list(XD.ssr_search_blobs(html))
        st = XD.search_state(blobs[0])
        assert [u.handle for u in st.users] == [HANDLE] and st.bottom_cursor == "C1"

    def test_x_saying_the_timeline_ended(self):
        st = XD.search_state({"data": {"timeline": {"instructions": [
            {"__typename": "TimelineTerminateTimeline", "direction": "TopAndBottom"}]}}})
        assert st.ended


# --------------------------------------------- the real X engine, end to end

class DocumentExtension(FakeExtension):
    """Serves x-web pages: on goto, the page itself arrives as the Document
    response, carrying its embedded answers -- no GraphQL call follows."""

    def __init__(self, bridge, documents):
        super().__init__(bridge)
        self.documents = documents

    def _handle(self, msg):
        if msg["cmd"] != "goto":
            return super()._handle(msg)
        self.gotos.append(msg)
        url, tab = msg["url"], msg.get("tabId")
        self._answer(msg, {"url": url, "status": 200, "requestId": "doc"})
        self.bridge.feed(json.dumps({"event": "url", "tabId": tab, "url": url}))
        path = url.split("x.com", 1)[-1].split("?", 1)[0]
        if path in self.documents:
            self._req += 1
            rid = f"d{self._req}"
            self.bodies[rid] = self.documents[path]
            self.bridge.feed(json.dumps({
                "event": "response", "tabId": tab, "requestId": rid, "url": url,
                "status": 200, "resourceType": "Document", "method": "GET", "headers": {}}))


def _analysis_opts():
    return ScanOptions(evidence=None, ephemeral_screenshot=False, timeout=5,
                       settle=0.5, delay=0)


class TestXAnalysisRunsOnTheExtension:
    @pytest.mark.asyncio
    async def test_a_profile_is_read_from_the_page_itself(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
        b = Bridge()
        about = {"data": {"user_result_by_screen_name": {"result": {
            "__typename": "User", "core": {"screen_name": HANDLE},
            "about_profile": {"account_based_in": "India"}}}}}
        ext = DocumentExtension(b, {
            f"/{HANDLE}": _page(_profile_answer([_tweet("1", MAY_15)], full=False),
                                _profile_answer([_tweet("1", MAY_15)])),
            f"/{HANDLE}/about": _page(about),
        })
        await ext.connect()

        scraper = XA.Scraper(_analysis_opts(), [])
        scraper.session.ctx = ExtensionContext("twitter", b)   # no browser launched
        row = await scraper.process(f"https://x.com/{HANDLE}", "Acme", "test")

        assert row.status in ("OK", "PARTIAL"), row.notes
        assert row.followers == 999 and row.friends == 295
        assert row.created_iso == "2018-05-11"
        assert row.last_post_iso == "2026-05-15"
        # the slim copy embedded first must not win over the full one
        assert row.profile_name == "Acme One"
        assert ext.gotos[0]["url"].startswith(f"https://x.com/{HANDLE}")


# --------------------------------------------------------------- the runner

PLATFORM = "twitter"


class _FakeScraper:
    fail_urls: set[str] = set()

    def __init__(self, options, cookies, session_id="", anonymous=False):
        self.session = object()
        self.seen: list[str] = []

    async def start(self):
        pass

    async def stop(self):
        pass

    async def pause(self, mult=1.0):
        pass

    async def one(self, url, target, feed, known=None):
        self.seen.append(url)
        if url in self.fail_urls:
            raise RuntimeError("checkpoint detected")
        return Row(url=url, target=target, status="OK", profile_name="Someone")


class _FakePlatform:
    def scraper(self):
        return _FakeScraper


@pytest.fixture
def in_chrome(monkeypatch):
    """X set to the extension; the pool booby-trapped so any use of it fails
    the test."""
    monkeypatch.setattr(settings, "browser_extension_platforms", "twitter")
    touched: list[str] = []

    async def _claim(*a, **k):
        touched.append("claim")
        raise AssertionError("a pooled account was claimed")

    async def _mark(*a, **k):
        touched.append("mark_failed")

    monkeypatch.setattr(R.sessions_engine, "session_for_job", _claim)
    monkeypatch.setattr(R.sessions_engine, "mark_session_failed", _mark)
    monkeypatch.setattr(R.sessions_engine, "release_claim", lambda *a, **k: None)
    monkeypatch.setattr(R.registry, "get", lambda pid: _FakePlatform())

    async def _no_save(*a, **kw):
        return None

    monkeypatch.setattr(R.results_db, "save", _no_save)
    monkeypatch.setitem(R._PLATFORM_CONCURRENCY, PLATFORM, 1)
    monkeypatch.setitem(R._PLATFORM_INTER_BATCH_DELAY, PLATFORM, 0.0)
    _FakeScraper.fail_urls = set()
    return touched


def _job(urls):
    items = [R.AnalysisItem(id=f"i{n}", raw_url=u, url=u, platform=PLATFORM, entity_id=f"e{n}")
             for n, u in enumerate(urls)]
    job = R.AnalysisJob(id="job1", items=items, total=len(items), target_name="Acme")
    job.platform_progress[PLATFORM] = {"status": "pending", "total": len(items),
                                       "completed": 0, "display_name": "X (Twitter)"}
    return job, items


class _Connected:
    """One unnamed Chrome (the single-Chrome setup)."""
    connected = True

    async def wait_connected(self, timeout=None):
        return True

    def chromes(self):
        return [SimpleNamespace(name="")]

    def get(self, name=""):
        return Bridge()


class _Gone:
    connected = False

    async def wait_connected(self, timeout=None):
        return False

    def chromes(self):
        return []

    def get(self, name=""):
        return Bridge()


class TestAnalysisRunnerUsesTheChrome:
    @pytest.mark.asyncio
    async def test_every_url_read_with_no_pooled_account(self, monkeypatch, in_chrome):
        monkeypatch.setattr(R, "extension_bridge", _Connected())
        job, items = _job([f"https://x.com/a{n}" for n in range(3)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert [it.status for it in items] == ["done"] * 3, [it.error for it in items]
        assert in_chrome == []                      # pool never claimed or marked

    @pytest.mark.asyncio
    async def test_not_connected_says_so_on_every_url(self, monkeypatch, in_chrome):
        monkeypatch.setattr(R, "extension_bridge", _Gone())
        job, items = _job(["https://x.com/a0", "https://x.com/a1"])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert all(it.status == "error" for it in items)
        assert all("extension is not connected" in it.error for it in items)
        assert in_chrome == []

    @pytest.mark.asyncio
    async def test_a_stopped_login_ends_the_platform_and_keeps_the_rest_owed(
            self, monkeypatch, in_chrome):
        monkeypatch.setattr(R, "extension_bridge", _Connected())
        _FakeScraper.fail_urls = {"https://x.com/a1"}
        job, items = _job([f"https://x.com/a{n}" for n in range(4)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert items[0].status == "done"
        left = items[1:]
        assert all(it.status == "error" for it in left)
        assert all("your Chrome's" in it.error and "login was stopped" in it.error
                   for it in left), [it.error for it in left]
        assert in_chrome == []                      # no pool entry marked failed


# ---------------------------------- a late timeline is waited for, not skipped

OLD_REPLY = 1665014400000       # 2022-10-06


class LateTimelineExtension(FakeExtension):
    """The classic client, as CyfirmaR was served on 2026-12-10: the profile
    answer lands at once, the posts timeline a moment later, and the replies
    tab holds only a years-old reply."""

    def __init__(self, bridge, delay_s=0.2):
        super().__init__(bridge)
        self.delay_s = delay_s

    def _xhr(self, tab, url, body):
        self._req += 1
        rid = f"x{self._req}"
        self.bodies[rid] = body
        self.bridge.feed(json.dumps({
            "event": "response", "tabId": tab, "requestId": rid, "url": url,
            "status": 200, "resourceType": "XHR", "method": "GET", "headers": {}}))

    def _handle(self, msg):
        if msg["cmd"] != "goto":
            return super()._handle(msg)
        self.gotos.append(msg)
        url, tab = msg["url"], msg.get("tabId")
        self._answer(msg, {"url": url, "status": 200, "requestId": "doc"})
        self.bridge.feed(json.dumps({"event": "url", "tabId": tab, "url": url}))
        gql = "https://x.com/i/api/graphql/q/"
        if "/with_replies" in url:
            return self._xhr(tab, gql + "UserRepliesTimeline", json.dumps(
                _profile_answer([_tweet("9", OLD_REPLY)])))
        if url.split("?")[0].endswith(f"/{HANDLE}"):
            self._xhr(tab, gql + "UserByScreenName", json.dumps(_profile_answer()))
            asyncio.get_running_loop().call_later(
                self.delay_s, self._xhr, tab, gql + "UserOriginalsTimeline",
                json.dumps(_profile_answer([_tweet("1", MAY_15)])))


class TestALateTimelineIsWaitedFor:
    @pytest.mark.asyncio
    async def test_last_post_comes_from_the_posts_not_an_old_reply(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
        b = Bridge()
        ext = LateTimelineExtension(b, delay_s=0.2)
        await ext.connect()
        scraper = XA.Scraper(_analysis_opts(), [])
        scraper.session.ctx = ExtensionContext("twitter", b)
        row = await scraper.process(f"https://x.com/{HANDLE}", "Acme", "test")
        assert row.last_post_iso == "2026-05-15", row.notes
        assert not any("/with_replies" in g["url"] for g in ext.gotos)

    @pytest.mark.asyncio
    async def test_a_date_from_the_replies_tab_says_so(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
        b = Bridge()
        ext = LateTimelineExtension(b, delay_s=60)      # the timeline never comes
        await ext.connect()
        scraper = XA.Scraper(_analysis_opts(), [])
        scraper.session.ctx = ExtensionContext("twitter", b)
        row = await scraper.process(f"https://x.com/{HANDLE}", "Acme", "test")
        assert row.last_post_iso == "2022-10-06"
        assert "replies tab" in row.notes
