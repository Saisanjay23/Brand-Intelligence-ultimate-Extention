"""Each Chrome profile has the habits of one person (backend/extension/persona.py).

Proved here, with no browser:
  * the same profile gets the same persona every time; two profiles, or the
    same name on two installs, get different ones;
  * typing at the persona's pace, with typos it takes back -- the text that
    ends up in the box is always the text asked for;
  * mouse moves follow Fitts's law, and an overshoot still ends on target;
  * a trackpad scroll is many small easing deltas that add up exactly;
  * a look back up still scrolls the distance asked for in total.
"""

from __future__ import annotations

import asyncio
import dataclasses
import statistics

import pytest

from backend.config.settings import settings
from backend.extension import persona as P
from backend.extension.bridge import Bridge
from backend.extension.page import ExtensionContext
from backend.tests.test_chrome_extension_human import Recorder


@pytest.fixture
def salt(monkeypatch):
    """A fixed install salt, and no cached personas from another test."""
    box = {"salt": "install-1"}
    monkeypatch.setattr(P, "_salt", lambda: box["salt"])
    P._cached.cache_clear()
    yield box
    P._cached.cache_clear()


@pytest.fixture
def no_wait(monkeypatch):
    slept: list[float] = []
    real = asyncio.sleep

    async def _sleep(d=0, *a, **k):
        slept.append(d)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return slept


async def _page(persona: P.Persona):
    b = Bridge()
    ext = Recorder(b)
    await ext.connect()
    ctx = ExtensionContext("twitter", b)
    ctx.persona = persona
    page = await ctx.new_page()
    page.viewport_size = {"width": 1280, "height": 800}
    return ext, page


def _with(**changes) -> P.Persona:
    return dataclasses.replace(P.baseline("T"), **changes)


class TestOnePersonPerProfile:
    def test_the_same_profile_is_the_same_person_every_time(self, salt):
        assert P.for_chrome("Profile A") == P.for_chrome("Profile A")
        P._cached.cache_clear()
        assert P.for_chrome("Profile A") == P.for_chrome("Profile A"), "survives a restart"

    def test_two_profiles_are_two_people(self, salt):
        a, b = P.for_chrome("Profile A"), P.for_chrome("Profile B")
        assert a.seed != b.seed
        assert (a.key_gap_s, a.fitts_b_s, a.read_pace) != (b.key_gap_s, b.fitts_b_s, b.read_pace)

    def test_the_same_name_on_another_install_is_someone_else(self, salt):
        first = P.for_chrome("Profile A")
        salt["salt"] = "install-2"
        assert P.for_chrome("Profile A").seed != first.seed

    def test_the_seed_never_contains_the_token(self, salt):
        assert "install-1" not in P.for_chrome("Profile A").seed

    def test_every_habit_is_in_a_human_range(self, salt):
        for n in range(40):
            p = P.for_chrome(f"Profile {n}")
            assert 0.07 <= p.key_gap_s <= 0.17
            assert 0 <= p.typo_rate <= 0.025
            assert p.scroll_device in ("wheel", "trackpad")
            assert 0.8 <= p.read_pace <= 1.3
            assert p.click_hold_s[0] < p.click_hold_s[1]

    def test_both_scroll_devices_occur(self, salt):
        devices = {P.for_chrome(f"Profile {n}").scroll_device for n in range(40)}
        assert devices == {"wheel", "trackpad"}

    def test_switched_off_every_profile_gets_the_baseline(self, salt, monkeypatch):
        monkeypatch.setattr(settings, "extension_personas_enabled", False)
        a, b = P.for_chrome("Profile A"), P.for_chrome("Profile B")
        assert a.key_gap_s == b.key_gap_s == P.baseline().key_gap_s

    def test_a_context_takes_its_chromes_persona(self, salt):
        ctx = ExtensionContext("twitter", Bridge(name="Profile A"))
        assert ctx.persona == P.for_chrome("Profile A")


def _typed(ext) -> str:
    """The text a box would hold after these key events."""
    out: list[str] = []
    for m in ext.input:
        if m["cmd"] != "key":
            continue
        if m.get("key") == "Backspace":
            out.pop()
        elif m.get("text") is not None:
            out.append(m["text"])
    return "".join(out)


class TestTyping:
    @pytest.mark.asyncio
    async def test_typos_are_taken_back_and_the_text_is_right(self, no_wait):
        ext, page = await _page(_with(typo_rate=1.0))
        await page.keyboard.type("Cyfirma Labs")
        assert any(m.get("key") == "Backspace" for m in ext.input), "no typo was made"
        assert _typed(ext) == "Cyfirma Labs"

    @pytest.mark.asyncio
    async def test_no_typo_on_the_first_key_or_on_digits(self, no_wait):
        ext, page = await _page(_with(typo_rate=1.0))
        await page.keyboard.type("2026")
        assert not any(m.get("key") == "Backspace" for m in ext.input)
        assert _typed(ext) == "2026"

    @pytest.mark.asyncio
    async def test_a_slow_typist_is_slower_than_a_fast_one(self, no_wait):
        _, fast = await _page(_with(key_gap_s=0.08))
        await fast.keyboard.type("brand intelligence")
        fast_gaps = list(no_wait)
        no_wait.clear()
        _, slow = await _page(_with(key_gap_s=0.16))
        await slow.keyboard.type("brand intelligence")
        assert statistics.median(no_wait) > statistics.median(fast_gaps) * 1.4

    def test_a_typo_is_a_neighbouring_key(self):
        import random
        r = random.Random(1)
        for _ in range(50):
            wrong = P.typo_for("g", r)
            assert wrong in "tyfhvb"
        assert P.typo_for("G", r).isupper()
        assert P.typo_for("7", r) == ""


def _moves(ext):
    return [(m["x"], m["y"]) for m in ext.input if m["cmd"] == "mouse" and m["type"] == "mouseMoved"]


class TestTheMouse:
    @pytest.mark.asyncio
    async def test_far_and_small_takes_longer_than_near_and_big(self, no_wait):
        _, page = await _page(_with(fitts_a_s=0.1, fitts_b_s=0.12))
        page.mouse.x, page.mouse.y = 100.0, 100.0
        await page.mouse.move(1100, 700, target_width=12)
        far = sum(no_wait)
        no_wait.clear()
        page.mouse.x, page.mouse.y = 100.0, 100.0
        await page.mouse.move(160, 130, target_width=200)
        assert far > sum(no_wait) * 2

    @pytest.mark.asyncio
    async def test_an_overshoot_goes_past_and_comes_back(self, no_wait):
        ext, page = await _page(_with(overshoot_rate=1.0))
        page.mouse.x, page.mouse.y = 100.0, 400.0
        await page.mouse.move(900, 400)
        xs = [x for x, _ in _moves(ext)]
        assert max(xs) > 900, "never went past the target"
        assert _moves(ext)[-1] == (900, 400), "must end on the target"

    @pytest.mark.asyncio
    async def test_the_cursor_is_never_reported_off_target_at_the_end(self, no_wait):
        ext, page = await _page(_with(overshoot_rate=0.5))
        for tx, ty in [(300, 200), (1000, 650), (640, 400)]:
            await page.mouse.move(tx, ty)
            assert _moves(ext)[-1] == (tx, ty)
            assert (page.mouse.x, page.mouse.y) == (tx, ty)


def _wheels(ext):
    return [m["deltaY"] for m in ext.input if m["cmd"] == "mouse" and m["type"] == "mouseWheel"]


class TestScrolling:
    @pytest.mark.asyncio
    async def test_a_trackpad_swipes_in_small_easing_deltas(self, no_wait):
        ext, page = await _page(_with(scroll_device="trackpad"))
        await page.mouse.wheel(0, 1000)
        d = _wheels(ext)
        assert sum(d) == 1000
        assert len(d) >= 20 and max(d) < 100, "a trackpad is not 100 px notches"
        assert len(set(d)) > 5
        assert d[0] > d[5], "a swipe eases out"

    @pytest.mark.asyncio
    async def test_a_wheel_still_turns_in_notches(self, no_wait):
        ext, page = await _page(_with(scroll_device="wheel"))
        await page.mouse.wheel(0, 800)
        assert _wheels(ext) == [100] * 8

    @pytest.mark.asyncio
    @pytest.mark.parametrize("device", ["wheel", "trackpad"])
    async def test_a_look_back_up_still_ends_the_same_distance_down(self, no_wait, device):
        ext, page = await _page(_with(scroll_device=device, scroll_back_rate=1.0))
        await page.mouse.wheel(0, 900)
        d = _wheels(ext)
        assert any(x < 0 for x in d), "never scrolled back"
        assert sum(d) == 900

    @pytest.mark.asyncio
    async def test_a_short_scroll_is_not_looked_back_on(self, no_wait):
        ext, page = await _page(_with(scroll_back_rate=1.0))
        await page.mouse.wheel(0, 200)
        assert all(x > 0 for x in _wheels(ext))


class TestReadingPace:
    @pytest.mark.asyncio
    async def test_a_slow_reader_pauses_longer(self, monkeypatch):
        from backend.extension.session import ExtensionSession
        from backend.platforms.scan_options import DiscoveryOptions

        asked: list[float] = []

        async def _pause(self, context="default", scale=1.0):
            asked.append(scale)

        monkeypatch.setattr("backend.stealth.human.Human.pause", _pause)
        for pace in (0.8, 1.3):
            s = ExtensionSession(DiscoveryOptions(), "twitter", bridge=Bridge(name="A"))
            s.ctx.persona = _with(read_pace=pace)
            await s.pause()
        assert asked[1] / asked[0] == pytest.approx(1.3 / 0.8)
