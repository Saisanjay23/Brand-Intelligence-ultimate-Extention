"""One Chrome profile per client, clients side by side, nothing missed.

What is proved here, with no browser:
  * each client gets a HOME profile, spread evenly and kept between runs;
  * a client never takes a profile another client is working in; a lone
    client borrows the idle ones and gives them back the moment another
    client asks (its worker stops with nothing in hand);
  * a profile logged out of a platform hands its work to a profile still
    logged in -- waiting for one busy with another client if it must --
    instead of leaving it unsearched;
  * the Scheduler runs one client per profile at once, each on its home,
    and pooled-account platforms still serve one client at a time.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.analysis import runner as R
from backend.config.settings import settings
from backend.discovery import runner as DR
from backend.extension import leases as L
from backend.extension.bridge import Bridge, chrome_hand_over
from backend.extension.leases import ChromeLeases, chrome_leases
from backend.services import scheduler_service as S
from backend.tests.test_chrome_extension_analysis import (PLATFORM, _job,  # noqa: F401
                                                         in_chrome)
from backend.tests.test_chrome_extension_profiles import (_ChromePlatform, _ChromeScraper,
                                                         _TwoChromes)
from backend.shared import account_budget


def _leases(tmp_path) -> ChromeLeases:
    return ChromeLeases(homes_path=tmp_path / "homes.json")


# ------------------------------------------------------------------ homes

class TestHomes:
    def test_clients_are_spread_evenly_and_kept(self, tmp_path):
        lz = _leases(tmp_path)
        names = ["A", "B", "C"]
        homes = [lz.home_for(f"client{n}", names) for n in range(6)]
        assert sorted(homes) == ["A", "A", "B", "B", "C", "C"]
        # kept across a restart (a new instance reading the same file)
        again = _leases(tmp_path)
        assert [again.home_for(f"client{n}", names) for n in range(6)] == homes
        assert json.loads((tmp_path / "homes.json").read_text())["client0"] == homes[0]

    def test_a_home_survives_its_profile_being_away_today(self, tmp_path):
        lz = _leases(tmp_path)
        assert lz.home_for("acme", ["A", "B"]) == "A"
        assert lz.home_for("acme", ["B"]) == "A"       # still A's client

    def test_a_pin_wins_and_clearing_picks_again(self, tmp_path):
        lz = _leases(tmp_path)
        lz.set_home("acme", "C")
        assert lz.home_for("acme", ["A", "B", "C"]) == "C"
        lz.set_home("acme", "")
        assert lz.home_for("acme", ["A", "B", "C"]) == "A"

    def test_a_batch_with_no_client_keeps_no_home(self, tmp_path):
        lz = _leases(tmp_path)
        assert lz.home_for(L.holder_for("", "job9"), ["A"]) == ""
        assert not (tmp_path / "homes.json").exists()


# ----------------------------------------------------------------- leases

class TestOneProfileOneClient:
    def test_each_client_leads_with_its_home(self, tmp_path):
        lz = _leases(tmp_path)
        lz.hold_back = True                     # no borrowing in this test
        lz.set_home("acme", "B")
        lz.set_home("zeta", "A")
        assert lz.take("acme", ["A", "B", "C"]) == ["B"]
        assert lz.take("zeta", ["A", "B", "C"]) == ["A"]

    def test_a_profile_in_use_is_never_taken(self, tmp_path):
        lz = _leases(tmp_path)
        lz.hold_back = True
        lz.set_home("acme", "A")
        lz.set_home("zeta", "A")                # same home, busy
        assert lz.take("acme", ["A", "B"]) == ["A"]
        assert lz.take("zeta", ["A", "B"]) == ["B"]     # the free one instead
        assert lz.take("third", ["A", "B"]) == []       # nothing free: wait

    def test_a_lone_client_borrows_and_gives_back(self, tmp_path):
        lz = _leases(tmp_path)
        lz.set_home("acme", "A")
        assert lz.take("acme", ["A", "B", "C"]) == ["A", "B", "C"]
        assert lz.still_mine("acme", "C")
        # another client arrives: takes a borrowed profile as its own
        assert lz.take("zeta", ["A", "B", "C"]) == ["B"]
        assert not lz.still_mine("acme", "B")   # acme's worker there stops
        assert lz.still_mine("acme", "A")       # its own home is never taken

    def test_hold_back_keeps_idle_profiles_for_queued_clients(self, tmp_path):
        lz = _leases(tmp_path)
        lz.hold_back = True
        assert lz.take("acme", ["A", "B", "C"]) == ["A"]

    def test_release_frees_every_profile_of_the_client(self, tmp_path):
        lz = _leases(tmp_path)
        lz.take("acme", ["A", "B"])
        lz.release("acme")
        assert lz.status()["leases"] == {}

    @pytest.mark.asyncio
    async def test_use_releases_only_when_the_last_platform_ends(self, tmp_path):
        lz = _leases(tmp_path)
        async with lz.use("acme"):
            async with lz.use("acme"):
                lz.take("acme", ["A"])
            assert lz.holder_of("A") == "acme"  # the other platform still runs
        assert lz.holder_of("A") == ""

    @pytest.mark.asyncio
    async def test_a_waiting_client_gets_the_next_free_profile(self, tmp_path):
        lz = _leases(tmp_path)
        lz.hold_back = True
        lz.take("acme", ["A"])
        notes: list[str] = []
        waiter = asyncio.ensure_future(lz.wait_take(
            "zeta", lambda: ["A"], on_wait=notes.append, wait_s=5))
        await asyncio.sleep(0.05)
        assert not waiter.done() and "busy" in notes[0]
        lz.release("acme")
        assert await asyncio.wait_for(waiter, 2) == ["A"]

    @pytest.mark.asyncio
    async def test_two_clients_waiting_on_each_other_give_up_at_once(self, tmp_path):
        lz = _leases(tmp_path)
        lz.hold_back = True
        lz.take("acme", ["A"])
        lz.take("zeta", ["B"])
        # acme needs B (A is logged out of what it is doing), zeta needs A
        first = asyncio.ensure_future(lz.wait_take("acme", lambda: ["B"], wait_s=30))
        await asyncio.sleep(0.05)
        second = await asyncio.wait_for(lz.wait_take("zeta", lambda: ["A"], wait_s=30), 3)
        assert second == []
        lz.release("zeta")
        assert await asyncio.wait_for(first, 5) == ["B"]

    @pytest.mark.asyncio
    async def test_waiting_ends_and_says_nothing_was_free(self, tmp_path):
        lz = _leases(tmp_path)
        lz.take("acme", ["A"])
        assert await lz.wait_take("zeta", lambda: ["A"], wait_s=0.05) == []

    @pytest.mark.asyncio
    async def test_a_waiting_client_stops_others_borrowing(self, tmp_path):
        lz = _leases(tmp_path)
        lz.hold_back = True
        lz.take("acme", ["A"])
        seen = ["A"]
        waiter = asyncio.ensure_future(lz.wait_take("zeta", lambda: list(seen), wait_s=5))
        await asyncio.sleep(0.05)
        lz.hold_back = False
        # B connects: acme may not borrow it while zeta waits ...
        assert lz.take("acme", ["A", "B"]) == ["A"]
        # ... and zeta, looking again, gets it
        seen.append("B")
        lz.release("nobody")
        lz._wake()
        assert await asyncio.wait_for(waiter, 3) == ["B"]


# --------------------------------------------------------------- failover

class TestLoggedOutHandsOver:
    def test_the_last_in_the_round_hands_over_when_a_spare_exists(self):
        peers = {"alive": 1, "spare": 2}
        assert chrome_hand_over({"chrome": "A", "peers": peers}) is True
        assert peers["out_A"] and peers["alive"] == 0

    def test_no_spare_still_stops_the_platform(self):
        peers = {"alive": 1, "spare": 0}
        assert chrome_hand_over({"chrome": "A", "peers": peers}) is False

    @pytest.mark.asyncio
    async def test_discovery_leases_and_counts_the_spares(self, monkeypatch):
        hub = _TwoChromes(("A", "B", "C"))
        monkeypatch.setattr(DR, "extension_bridge", hub)
        chrome_leases.hold_back = True
        chrome_leases.set_home("acme", "B")
        job = SimpleNamespace(id="j1", group_id="acme", quick_search_id="",
                              chrome_preferred="", cancel=asyncio.Event())
        run = SimpleNamespace(hard_stop="", prog=SimpleNamespace(note=""))
        peers: dict = {}
        names = await DR._leased_chromes(job, run, peers)
        assert names == ["B"] and peers["spare"] == 2
        items = DR._chrome_items(peers, names, DR._job_holder(job))
        assert [i["chrome"] for i in items] == ["B"] and items[0]["holder"] == "acme"
        # B is logged out of this platform: it hands over, not stops
        assert chrome_hand_over(items[0]) is True
        again = await DR._leased_chromes(job, run, peers)
        assert again and "B" not in again

    @pytest.mark.asyncio
    async def test_analysis_home_logged_out_another_profile_finishes(
            self, monkeypatch, in_chrome):
        monkeypatch.setattr(R, "extension_bridge", _TwoChromes(("A", "B")))
        monkeypatch.setattr(R.registry, "get", lambda pid: _ChromePlatform())

        async def _hold(*a, **k):
            return True

        monkeypatch.setattr(account_budget, "hold", _hold)
        _ChromeScraper.reads = []
        _ChromeScraper.refuse = "A"              # A's login is stopped
        chrome_leases.hold_back = True           # one profile per client
        chrome_leases.set_home("acme", "A")
        job, items = _job([f"https://x.com/a{n}" for n in range(4)])
        job.org_id = "acme"
        await R.AnalysisRunner()._scrape_platform_leased(job, PLATFORM, items)
        assert [it.status for it in items] == ["done"] * 4, [it.error for it in items]
        assert {c for c, _ in _ChromeScraper.reads} == {"B"}
        assert chrome_leases.status()["leases"] == {}   # given back at the end

    @pytest.mark.asyncio
    async def test_analysis_waits_for_a_profile_busy_with_another_client(
            self, monkeypatch, in_chrome):
        monkeypatch.setattr(R, "extension_bridge", _TwoChromes(("A", "B")))
        monkeypatch.setattr(R.registry, "get", lambda pid: _ChromePlatform())

        async def _hold(*a, **k):
            return True

        monkeypatch.setattr(account_budget, "hold", _hold)
        _ChromeScraper.reads = []
        _ChromeScraper.refuse = "A"
        chrome_leases.hold_back = True
        chrome_leases.set_home("acme", "A")
        chrome_leases.take("zeta", ["B"])       # B busy with another client
        job, items = _job([f"https://x.com/a{n}" for n in range(2)])
        job.org_id = "acme"
        task = asyncio.ensure_future(
            R.AnalysisRunner()._scrape_platform_leased(job, PLATFORM, items))
        await asyncio.sleep(0.3)
        assert not task.done()                  # waiting, not giving up
        chrome_leases.release("zeta")
        await asyncio.wait_for(task, 10)
        assert [it.status for it in items] == ["done"] * 2, [it.error for it in items]
        assert {c for c, _ in _ChromeScraper.reads} == {"B"}


# --------------------------------------------------------------- scheduler

def _engine(monkeypatch) -> S.SchedulerEngine:
    engine = S.SchedulerEngine()

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(engine, "_flush", _noop)
    monkeypatch.setattr(engine, "_rest_between_clients", _noop)
    return engine


class TestSchedulerSideBySide:
    @pytest.fixture
    def three_chromes(self, monkeypatch):
        monkeypatch.setattr(settings, "browser_extension_platforms", "twitter")
        monkeypatch.setattr(settings, "scheduler_parallel_clients", 0)
        hub = SimpleNamespace(chromes=lambda: [Bridge(n) for n in ("A", "B", "C")])
        monkeypatch.setattr(S, "extension_bridge", hub)

    @pytest.mark.asyncio
    async def test_one_client_per_profile_at_once_each_on_its_home(
            self, monkeypatch, three_chromes):
        engine = _engine(monkeypatch)
        running, peak, ran = set(), [0], []

        async def turn(entry):
            running.add(entry["client_id"])
            peak[0] = max(peak[0], len(running))
            await asyncio.sleep(0.02)
            running.discard(entry["client_id"])
            ran.append((entry["client_id"], entry.get("chrome")))
            return True

        entries = [{"client_id": f"c{n}"} for n in range(6)]
        await engine._sweep_slots(entries, turn)
        assert sorted(c for c, _ in ran) == [f"c{n}" for n in range(6)]   # none missed
        assert peak[0] == 3
        homes = chrome_leases.homes()
        assert all(chrome == homes[c] for c, chrome in ran)
        assert sorted(homes.values()) == ["A", "A", "B", "B", "C", "C"]
        assert chrome_leases.hold_back is False

    @pytest.mark.asyncio
    async def test_idle_profiles_are_held_back_until_a_slot_runs_dry(
            self, monkeypatch, three_chromes):
        engine = _engine(monkeypatch)
        at_start: list[bool] = []
        late: list[bool] = []

        async def turn(entry):
            at_start.append(chrome_leases.hold_back)
            await asyncio.sleep(0.2 if entry["client_id"] == "c0" else 0.01)
            if entry["client_id"] == "c0":
                late.append(chrome_leases.hold_back)
            return True

        await engine._sweep_slots([{"client_id": f"c{n}"} for n in range(4)], turn)
        assert all(at_start)            # no borrowing while clients still start
        assert late == [False]          # the other slots ran dry: c0 may borrow
        assert chrome_leases.hold_back is False

    @pytest.mark.asyncio
    async def test_without_chrome_platforms_clients_run_one_after_another(self, monkeypatch):
        monkeypatch.setattr(settings, "browser_extension_platforms", "")
        engine = _engine(monkeypatch)
        running, peak = set(), [0]

        async def turn(entry):
            running.add(entry["client_id"])
            peak[0] = max(peak[0], len(running))
            await asyncio.sleep(0.01)
            running.discard(entry["client_id"])
            return True

        order = []
        entries = [{"client_id": f"c{n}"} for n in range(3)]

        async def turn_logged(entry):
            order.append(entry["client_id"])
            return await turn(entry)

        await engine._sweep_slots(entries, turn_logged)
        assert peak[0] == 1 and order == ["c0", "c1", "c2"]

    @pytest.mark.asyncio
    async def test_setting_one_keeps_the_old_serial_run(self, monkeypatch, three_chromes):
        monkeypatch.setattr(settings, "scheduler_parallel_clients", 1)
        assert _engine(monkeypatch)._slots(5) == [""]

    @pytest.mark.asyncio
    async def test_the_gap_closing_lap_runs_side_by_side_too(self, monkeypatch, three_chromes):
        engine = _engine(monkeypatch)
        lapped: list[tuple[str, str]] = []

        async def _run_entry(entry, *, only_owed=False):
            assert only_owed
            await asyncio.sleep(0.01)            # a real sweep takes time
            lapped.append((entry["client_id"], entry.get("chrome", "")))

        monkeypatch.setattr(engine, "_run_entry", _run_entry)
        entries = [{"client_id": f"c{n}", "owed": 2, "owed_checked": True, "swept": True}
                   for n in range(3)]
        await engine._close_gaps(entries)
        assert sorted(c for c, _ in lapped) == ["c0", "c1", "c2"]
        assert {ch for _, ch in lapped} == {"A", "B", "C"}

    @pytest.mark.asyncio
    async def test_stop_cancels_every_client_in_flight(self, monkeypatch):
        engine = _engine(monkeypatch)
        cancelled: list[str] = []

        async def _cancel(job_id):
            cancelled.append(job_id)

        monkeypatch.setattr(S.discovery_runner, "cancel", _cancel)
        await engine._lock.acquire()
        try:
            engine._current_jobs = {"j1", "j2", "j3"}
            assert await engine.stop()
        finally:
            engine._lock.release()
        assert sorted(cancelled) == ["j1", "j2", "j3"]
