"""What a site's own scripts can see of the extension's mouse, wheel and
keyboard -- shaped like a person's (backend/extension/page.py, "human input").

Before: the cursor started at (0,0) and teleported in straight lines, every
wheel event fired at that corner, one wheel event scrolled 700-1100 px, and
keys arrived with no gap. Each of those is checked here, with no browser.
Also: a worker browses on in ONE tab instead of a new window per page.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.extension.bridge import Bridge
from backend.extension import persona
from backend.extension.page import ExtensionContext
from backend.tests.test_chrome_extension import FakeExtension


class Recorder(FakeExtension):
    def __init__(self, bridge):
        super().__init__(bridge)
        self.input: list[dict] = []
        self.new_tabs = 0

    def _handle(self, msg):
        if msg["cmd"] in ("mouse", "key"):
            self.input.append(msg)
        if msg["cmd"] == "key":
            return self._answer(msg, {})
        if msg["cmd"] == "newTab":
            self.new_tabs += 1
        return super()._handle(msg)


@pytest.fixture
def no_wait(monkeypatch):
    slept: list[float] = []
    real = asyncio.sleep

    async def _sleep(d=0, *a, **k):
        slept.append(d)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return slept


async def _page():
    b = Bridge()
    ext = Recorder(b)
    await ext.connect()
    ctx = ExtensionContext("twitter", b)
    # The middle-of-the-range habits, so counts here do not depend on which
    # persona this machine's token happens to give an unnamed Chrome.
    ctx.persona = persona.baseline()
    page = await ctx.new_page()
    page.viewport_size = {"width": 1280, "height": 800}
    return ext, ctx, page


class TestTheMouseMovesLikeAHand:
    @pytest.mark.asyncio
    async def test_never_from_the_corner(self, no_wait):
        ext, _, page = await _page()
        await page.mouse.wheel(0, 300)
        first = ext.input[0]
        assert first["type"] == "mouseMoved"
        assert first["x"] > 100 and first["y"] > 100, first
        assert all(m["x"] > 0 and m["y"] > 0 for m in ext.input)

    @pytest.mark.asyncio
    async def test_a_move_is_a_curve_not_a_jump(self, no_wait):
        ext, _, page = await _page()
        page.mouse.x, page.mouse.y = 100.0, 100.0
        await page.mouse.move(900, 600)
        path = [(m["x"], m["y"]) for m in ext.input if m["type"] == "mouseMoved"]
        assert len(path) >= 15, "a long move must have many points"
        assert path[-1] == (900, 600)
        # not a straight line: some point is well off the chord
        off = [abs((600 - 100) * (x - 100) - (900 - 100) * (y - 100)) / 943.4 for x, y in path]
        assert max(off) > 5

    @pytest.mark.asyncio
    async def test_a_scroll_is_wheel_notches_not_one_jump(self, no_wait):
        ext, _, page = await _page()
        await page.mouse.wheel(0, 1000)
        wheels = [m for m in ext.input if m["type"] == "mouseWheel"]
        assert len(wheels) == 10 and all(w["deltaY"] == 100 for w in wheels)
        # fired where the cursor is, over the content
        assert all(200 < w["x"] < 1100 and 100 < w["y"] < 700 for w in wheels)
        # flicks with rests between them, not an even stream
        assert any(d >= 0.12 for d in no_wait)

    @pytest.mark.asyncio
    async def test_a_click_holds_the_button(self, no_wait):
        ext, _, page = await _page()
        await page.mouse.click(400, 300)
        kinds = [m["type"] for m in ext.input]
        assert kinds[-2:] == ["mousePressed", "mouseReleased"]
        assert "mouseMoved" in kinds[:-2]
        assert any(0.05 <= d <= 0.14 for d in no_wait), "no hold between press and release"


class TestTypingHasAPace:
    @pytest.mark.asyncio
    async def test_keys_arrive_with_uneven_gaps(self, no_wait):
        _, _, page = await _page()
        await page.keyboard.type("cyfirma labs")
        gaps = [d for d in no_wait if d > 0]
        assert len(gaps) >= 12
        assert len({round(g, 3) for g in gaps}) > 5, "every gap the same is a machine"
        assert all(g <= 0.45 for g in gaps)


class TestOneTabPerWorker:
    @pytest.mark.asyncio
    async def test_the_next_page_reuses_the_tab(self, no_wait):
        ext, ctx, page = await _page()
        page.mouse.x, page.mouse.y = 321.0, 222.0
        await page.close()
        again = await ctx.new_page()
        assert again.tab_id == page.tab_id and ext.new_tabs == 1
        assert ext.closed_tabs == []
        assert (again.mouse.x, again.mouse.y) == (321.0, 222.0), "the cursor stays put"
        await ctx.close()
        assert ext.closed_tabs == [page.tab_id]

    @pytest.mark.asyncio
    async def test_two_pages_at_once_still_get_two_tabs(self, no_wait):
        ext, ctx, page = await _page()
        other = await ctx.new_page()
        assert other.tab_id != page.tab_id and ext.new_tabs == 2
        await ctx.close()
        assert sorted(ext.closed_tabs) == sorted([page.tab_id, other.tab_id])


class TestLessonsFromClaudeAndChatGPTExtensions:
    """Mechanisms both vendors' browser extensions use (read from their
    installed code, 2026-12-10), checked in ours."""

    def _bg(self):
        from pathlib import Path
        return (Path(__file__).resolve().parents[2] / "chrome-extension" / "background.js").read_text(encoding="utf-8")

    def test_mouse_events_carry_buttons_and_pressure(self):
        bg = self._bg()
        # a mousedown whose `buttons` is 0 is a known CDP-input tell
        assert "buttons: t.buttons" in bg and "force: 0.5" in bg
        assert 'pointerType: "mouse"' in bg
        assert 'button: t.buttons ? "left" : "none"' in bg

    def test_popups_cannot_freeze_a_tab(self):
        bg = self._bg()
        assert "Page.javascriptDialogOpening" in bg and "Page.handleJavaScriptDialog" in bg

    def test_a_crashed_page_fails_at_once(self):
        assert "Inspector.targetCrashed" in self._bg()

    def test_attach_cannot_hang(self):
        bg = self._bg()
        assert "withTimeout(chrome.debugger.attach" in bg

    def test_runtime_enable_is_never_called(self):
        # the classic automation tell; Claude's extension calls it only for
        # console capture, ours never needs it
        bg = self._bg()
        assert '"Runtime.enable"' not in bg


class TestASilentChromeIsNotGivenWork:
    def test_quiet_for_too_long_means_gone(self, monkeypatch):
        import time as _time
        from backend.extension import bridge as B
        b = Bridge(name="A")
        b._send = lambda raw: None
        b.last_seen = _time.time()
        assert b.connected
        b.last_seen = _time.time() - B.STALE_AFTER_S - 1
        assert not b.connected, "a socket silent past the ping window must count as gone"
        b.feed('{"event": "ping"}')
        assert b.connected, "one ping brings it back"
