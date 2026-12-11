"""The extension's answer to stealth/browser.py's Session: the parts of a
session the discovery runner uses (ctx, start, stop, pause), with the
analyst's own Chrome as the browser.

No cookies go in and none are saved back: the login lives in that Chrome and
stays there. `start()` refuses -- loudly -- when the extension is not
connected or the Chrome is not logged in to the platform, so a sweep can
never run logged out and report "nothing found".
"""

from __future__ import annotations

from backend.extension.bridge import ExtensionDisconnected, bridge as default_bridge
from backend.extension.page import ExtensionContext
from backend.platforms import registry
from backend.shared.pushback import governor_for
from backend.platforms.scan_options import cancelled
from backend.stealth.browser import Session as _BrowserSession
from backend.stealth.human import BASE, Human


class NotLoggedIn(RuntimeError):
    """The analyst's Chrome is not logged in to this platform."""


class ExtensionSession:
    def __init__(self, options, platform_id: str, bridge=None) -> None:
        self.o = options
        self.platform = platform_id
        self.bridge = bridge or default_bridge
        self.ctx = ExtensionContext(platform_id, self.bridge)
        # Engines find the session that owns a context through this, as they
        # do on a launched browser (instagram's search asks it to rewrite
        # the search request's headers -- see rewrite_requests).
        self.ctx._bi_session = self
        self._rewrites: list[dict] = []
        self.human = Human(stop=lambda: cancelled(self.o))

    async def start(self) -> "ExtensionSession":
        if not self.bridge.connected:
            raise ExtensionDisconnected(
                f"{registry.display_name(self.platform)} is set to run in your Chrome "
                "(BROWSER_EXTENSION_PLATFORMS), but the Brand-Intel extension is not "
                "connected -- open Chrome and check the extension shows ON")
        # Imported here: sessions.manager pulls in the whole pool machinery.
        from backend.sessions import manager as sessions_engine
        if missing := await sessions_engine.missing_login_cookies(self.platform, self.ctx):
            raise NotLoggedIn(
                f"{self._which()} is not logged in to {registry.display_name(self.platform)} "
                f"(no {', '.join(missing)} cookie) -- log in there in that Chrome "
                "profile, then run again")
        return self

    def _which(self) -> str:
        """'your Chrome' or "your Chrome 'Profile B'": with several profiles
        connected, a refusal must say which one to go and fix."""
        name = getattr(self.bridge, "name", "") or ""
        return f"your Chrome {name!r}" if name else "your Chrome"

    async def pause(self, mult: float = 1.0) -> None:
        """Same pacing as a launched session (stealth/browser.py::Session.pause):
        the configured median, jitter, fatigue, and the platform governor's
        slow-down after any pushback."""
        if cancelled(self.o):
            return
        configured = getattr(self.o, "delay", 0) or 0
        scale = (configured / BASE["between_profiles"]) if configured else 1.0
        gov = governor_for(self.platform).gap_multiplier()
        # The person at this Chrome reads at their own pace (persona.py).
        pace = getattr(self.ctx.persona, "read_pace", 1.0) or 1.0
        await self.human.pause("between_profiles", scale * mult * gov * pace)

    async def rewrite_requests(self, url_parts: tuple[str, ...], rewrite) -> bool:
        """The extension's version of stealth/browser.py's rewrite_requests:
        every request from this session's tabs whose URL contains one of
        `url_parts` goes out with the headers `rewrite` sets, and without
        Chrome's client hints (sec-ch-ua*), which an app never sends.
        Everything else about it -- TLS, HTTP/2, cookies, fetch metadata --
        is the analyst's Chrome's own.

        Only Instagram's deep account search uses it: that endpoint answers
        nothing but an app User-Agent, so this is what keeps the search
        exactly as the main tool runs it. `rewrite` is asked once, on an
        empty header set, for the headers to put in; they are fixed for the
        session (the app identity is per account).

        Returns False if the extension refused (one older than 0.2.0); the
        engine then reports the search broken -- never sent unchanged."""
        try:
            set_headers = {str(k): str(v) for k, v in (rewrite({}) or {}).items()}
        except Exception:
            return False
        rule = {"parts": list(url_parts), "set": set_headers, "dropPrefixes": ["sec-ch-ua"]}
        try:
            await self.bridge.call("rewriteHeaders", owner=self.platform,
                                   rules=self._rewrites + [rule])
        except Exception as e:
            # Kept so the engine's next error can say WHY (ExtensionContext.request).
            version = (getattr(self.bridge, "info", None) or {}).get("version", "?")
            self.ctx.rewrite_error = (
                f"your Chrome's Brand-Intel extension (version {version}) cannot set the "
                f"Instagram search's app identity ({str(e)[:80]}) -- open chrome://extensions "
                f"and click Reload on Brand-Intel Browser Link; it needs version 0.2.0 or later")
            return False
        self._rewrites.append(rule)
        return True

    async def stop(self) -> None:
        if self._rewrites:
            self._rewrites = []
            try:
                await self.bridge.call("rewriteHeaders", owner=self.platform, rules=[])
            except Exception:
                pass  # disconnected: the extension forgets its rules on restart
        await self.ctx.close()

    # The evidence screenshot, exactly as a launched session takes it: wait
    # for real content to paint, shoot from the top, put the scroll back.
    # Borrowed rather than copied, so the two can never drift apart; they
    # only use page methods ExtensionPage provides.
    capture_evidence = _BrowserSession.capture_evidence
    wait_for_visible_content = _BrowserSession.wait_for_visible_content
    _settle_images = staticmethod(_BrowserSession._settle_images)
