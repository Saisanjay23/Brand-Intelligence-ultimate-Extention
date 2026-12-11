"""A working day per Chrome profile (backend/extension/rhythm.py), on a fake
clock: working hours, sessions with breaks, lunch, rest days -- and what the
analysis runner does with a Chrome that is resting.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.config.settings import settings
from backend.extension import persona as P
from backend.extension import rhythm
from backend.shared import account_budget

MONDAY = datetime(2026, 12, 14)


class Clock:
    def __init__(self, at: datetime):
        self.now = at.timestamp()
        self.slept = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.slept += seconds

    def at(self) -> datetime:
        return datetime.fromtimestamp(self.now)


@pytest.fixture
def day(monkeypatch):
    """Sessions on, 09:00-21:00, no lunch, no rest days, middle-of-the-range
    persona for everyone; the clock starts Monday 10:00."""
    monkeypatch.setattr(settings, "extension_sessions_enabled", True)
    monkeypatch.setattr(settings, "extension_personas_enabled", False)
    monkeypatch.setattr(settings, "extension_active_hours", "09:00-21:00")
    monkeypatch.setattr(settings, "extension_lunch_time", "")
    monkeypatch.setattr(settings, "extension_rest_days", "")
    monkeypatch.setattr(settings, "extension_session_minutes", 25.0)
    monkeypatch.setattr(settings, "extension_break_minutes", 5.0)
    clock = Clock(MONDAY.replace(hour=10))
    monkeypatch.setattr(rhythm, "_clock", clock)
    monkeypatch.setattr(rhythm, "_sleep", clock.sleep)
    rhythm.reset()
    return clock


def never():
    return False


class TestWorkingHours:
    @pytest.mark.asyncio
    async def test_in_hours_work_goes_ahead_at_once(self, day):
        assert await rhythm.hold("A", never) is True
        assert day.slept == 0

    @pytest.mark.asyncio
    async def test_at_night_the_chrome_is_resting_until_morning(self, day):
        day.now = MONDAY.replace(hour=3).timestamp()
        with pytest.raises(rhythm.ChromeResting) as e:
            await rhythm.hold("A", never)
        start = datetime.fromtimestamp(e.value.resets_at)
        assert start.date() == MONDAY.date()
        assert abs((start - MONDAY.replace(hour=9)).total_seconds()) <= 10 * 60
        assert "resting" in str(e.value) and "'A'" in str(e.value)
        assert day.slept == 0, "a night is never waited out inside a job"

    @pytest.mark.asyncio
    async def test_resting_is_a_spent_daily_limit_to_the_runners(self, day):
        day.now = MONDAY.replace(hour=23).timestamp()
        with pytest.raises(account_budget.DailyLimitReached):
            await rhythm.hold("A", never)

    @pytest.mark.asyncio
    async def test_late_evening_points_to_the_next_morning(self, day):
        day.now = MONDAY.replace(hour=22).timestamp()
        with pytest.raises(rhythm.ChromeResting) as e:
            await rhythm.hold("A", never)
        assert datetime.fromtimestamp(e.value.resets_at).date() == MONDAY.date() + timedelta(days=1)

    @pytest.mark.asyncio
    async def test_hours_may_run_past_midnight(self, day, monkeypatch):
        monkeypatch.setattr(settings, "extension_active_hours", "20:00-02:00")
        day.now = (MONDAY + timedelta(days=1)).replace(hour=1).timestamp()
        assert await rhythm.hold("A", never) is True

    @pytest.mark.asyncio
    async def test_blank_hours_mean_any_time(self, day, monkeypatch):
        monkeypatch.setattr(settings, "extension_active_hours", "")
        day.now = MONDAY.replace(hour=3).timestamp()
        assert await rhythm.hold("A", never) is True

    @pytest.mark.asyncio
    async def test_a_rest_day_rests_all_day(self, day, monkeypatch):
        monkeypatch.setattr(settings, "extension_rest_days", "sat,sun")
        sunday = MONDAY - timedelta(days=1)
        day.now = sunday.replace(hour=11).timestamp()
        with pytest.raises(rhythm.ChromeResting) as e:
            await rhythm.hold("A", never)
        assert "rest day" in str(e.value)
        assert datetime.fromtimestamp(e.value.resets_at).date() == MONDAY.date()

    @pytest.mark.asyncio
    async def test_switched_off_any_time_goes(self, day, monkeypatch):
        monkeypatch.setattr(settings, "extension_sessions_enabled", False)
        day.now = MONDAY.replace(hour=3).timestamp()
        assert await rhythm.hold("A", never) is True

    def test_each_persona_starts_its_day_at_its_own_time(self, day, monkeypatch):
        monkeypatch.setattr(settings, "extension_personas_enabled", True)
        monkeypatch.setattr(P, "_salt", lambda: "install")
        P._cached.cache_clear()
        starts = {rhythm.window(P.for_chrome(f"Profile {n}"), MONDAY.date())[0] for n in range(6)}
        P._cached.cache_clear()
        assert len(starts) == 6
        assert all(abs((s - MONDAY.replace(hour=9)).total_seconds()) <= 55 * 60 for s in starts)


async def _work(clock: Clock, chrome: str = "A", minutes: float = 0, step_s: float = 30):
    """Ask before an action every `step_s` seconds for `minutes`."""
    end = clock.now + minutes * 60
    while clock.now < end:
        assert await rhythm.hold(chrome, never)
        clock.now += step_s


class TestSessionsAndBreaks:
    @pytest.mark.asyncio
    async def test_a_long_stretch_of_work_has_breaks(self, day):
        await _work(day, minutes=120)
        # 25-minute sessions, 5-minute breaks: two hours of asking holds
        # several breaks, none absurd.
        assert 5 * 60 < day.slept < 60 * 60, day.slept

    @pytest.mark.asyncio
    async def test_a_short_job_takes_no_break(self, day):
        await _work(day, minutes=4)
        assert day.slept == 0

    @pytest.mark.asyncio
    async def test_a_stop_ends_the_break_at_once(self, day):
        await rhythm.hold("A", never)
        rhythm._states["A"].session_ends = day.now - 1      # the session is over
        stopped = {"yes": False}

        async def _sleep(s):
            day.now += s
            stopped["yes"] = True                           # Stop pressed during the break

        rhythm._sleep = _sleep
        assert await rhythm.hold("A", lambda: stopped["yes"]) is False

    @pytest.mark.asyncio
    async def test_every_worker_on_one_chrome_takes_the_same_break(self, day):
        await rhythm.hold("A", never)
        rhythm._states["A"].session_ends = day.now - 1
        before = day.now
        await rhythm.hold("A", never)                       # worker 1 takes the break
        back = day.now
        assert back > before
        assert await rhythm.hold("A", never) is True        # worker 2: break is over
        assert day.now == back

    @pytest.mark.asyncio
    async def test_two_chromes_keep_their_own_sessions(self, day):
        await rhythm.hold("A", never)
        await rhythm.hold("B", never)
        rhythm._states["A"].session_ends = day.now - 1
        before = day.now
        await rhythm.hold("B", never)
        assert day.now == before, "B is not on A's break"

    @pytest.mark.asyncio
    async def test_being_idle_counts_as_the_break(self, day):
        await rhythm.hold("A", never)
        rhythm._states["A"].session_ends = day.now + 60
        day.now += 40 * 60                                  # nothing asked for 40 minutes
        before = day.now
        assert await rhythm.hold("A", never)
        assert day.now == before
        assert rhythm._states["A"].session_ends > day.now   # a fresh session

    @pytest.mark.asyncio
    async def test_a_break_past_the_end_of_the_day_ends_the_day(self, day, monkeypatch):
        # The day ends 15:20-15:40; at 15:00 any break (at least 72 min with
        # a 240 min median) runs past it.
        monkeypatch.setattr(settings, "extension_active_hours", "09:00-15:30")
        monkeypatch.setattr(settings, "extension_break_minutes", 240.0)
        day.now = MONDAY.replace(hour=15).timestamp()
        await rhythm.hold("A", never)
        rhythm._states["A"].session_ends = day.now - 1
        with pytest.raises(rhythm.ChromeResting) as e:
            await rhythm.hold("A", never)
        assert "working day ended" in str(e.value)
        assert day.slept == 0
        assert datetime.fromtimestamp(e.value.resets_at).date() == MONDAY.date() + timedelta(days=1)


class TestLunch:
    @pytest.mark.asyncio
    async def test_lunch_is_waited_then_work_goes_on(self, day, monkeypatch):
        monkeypatch.setattr(settings, "extension_lunch_time", "13:00")
        p = P.for_chrome("A")
        start, end = rhythm.lunch(p, MONDAY.date())
        day.now = (start + timedelta(minutes=1)).timestamp()
        assert await rhythm.hold("A", never) is True
        assert day.now >= end.timestamp()
        assert 20 * 60 <= day.slept <= 70 * 60

    def test_status_says_where_each_chrome_is_in_its_day(self, day):
        assert rhythm.status("A")["state"] in ("ready", "working")
        day.now = MONDAY.replace(hour=3).timestamp()
        s = rhythm.status("A")
        assert s["state"] == "resting" and s["until"] > day.now
        assert set(s["persona"]) == {"typing_ms", "typo_pct", "scroll", "reading_pace"}


# ------------------------------------------------- the analysis runner, resting

from backend.analysis import runner as R  # noqa: E402
from backend.tests.test_chrome_extension_analysis import PLATFORM, _job, in_chrome  # noqa: E402,F401
from backend.tests.test_chrome_extension_profiles import _ChromeScraper, two_chromes  # noqa: E402,F401


class TestAnalysisWithARestingChrome:
    @pytest.mark.asyncio
    async def test_the_working_chrome_finishes_the_batch(self, two_chromes, in_chrome, monkeypatch):
        async def _hold(chrome, should_stop, **k):
            if chrome == "A":
                raise rhythm.ChromeResting("A", 0.0, "outside its working hours")
            return True

        monkeypatch.setattr(R.chrome_rhythm, "hold", _hold)
        job, items = _job([f"https://x.com/a{n}" for n in range(4)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert [it.status for it in items] == ["done"] * 4, [it.error for it in items]
        assert {c for c, _ in _ChromeScraper.reads} == {"B"}

    @pytest.mark.asyncio
    async def test_all_resting_says_so_not_daily_limit(self, two_chromes, in_chrome, monkeypatch):
        async def _hold(chrome, should_stop, **k):
            raise rhythm.ChromeResting(chrome, 0.0, "outside its working hours")

        monkeypatch.setattr(R.chrome_rhythm, "hold", _hold)
        job, items = _job([f"https://x.com/a{n}" for n in range(2)])
        await R.AnalysisRunner()._scrape_platform(job, PLATFORM, items)
        assert all(it.status != "done" for it in items)
        errors = " ".join(it.error or "" for it in items)
        assert "resting" in errors and "daily profile-visit limit" not in errors, errors
        assert _ChromeScraper.reads == []
