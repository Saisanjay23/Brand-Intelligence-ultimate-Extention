"""The live connections to the Brand-Intel Chrome extension -- one per
Chrome profile that has it installed (see BridgeHub at the bottom).

PROTOCOL (JSON text frames over the WebSocket in api/extension.py):

    backend -> extension   {"id": 7, "cmd": "goto", "tabId": 12, ...}
    extension -> backend   {"id": 7, "ok": true, "result": {...}}
                           {"id": 7, "ok": false, "error": "why"}
    extension -> backend   {"event": "response", "tabId": 12, ...}   (unasked)

A `Bridge` is ONE Chrome: a new connection under the same name replaces the
old one, and every command still waiting on the old one fails with
ExtensionDisconnected. That
failure is loud on purpose -- an engine that loses its browser mid-sweep must
end `error`, never `exhausted` with what it had.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from typing import Any, Callable, Optional

from backend.config.settings import settings
from backend.shared.logging import get_logger

log = get_logger("extension")


class ExtensionError(RuntimeError):
    """The extension answered, and the answer was a failure."""


class ExtensionDisconnected(ExtensionError):
    """No extension is connected, or it went away mid-command."""


class ExtensionTimeout(ExtensionError, TimeoutError):
    """The extension did not answer in time."""


# Events go to whoever registered for that tab. A handler is a plain
# function taking the event dict; it must not block (engines spawn tasks).
EventHandler = Callable[[dict], None]


# How long a run waits for a briefly-disconnected extension before refusing
# (see Bridge.wait_connected). Tests set it to 0.
RECONNECT_GRACE_S = 12.0


# The extension pings every 20 s; three missed pings and a bit = gone.
STALE_AFTER_S = 75.0


class Bridge:
    def __init__(self, name: str = "") -> None:
        # The name this Chrome gave itself in the extension's options
        # ("Profile A"). Labels its worker, keys its visit budget.
        self.name = name
        self._send: Optional[Callable[[str], Any]] = None
        self._close: Optional[Callable[[], Any]] = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._tab_handlers: dict[int, EventHandler] = {}
        self._connection_no = 0
        self.info: dict = {}
        self.connected_at: float = 0.0
        self.last_seen: float = 0.0

    # ------------------------------------------------------------ connection

    @property
    def connected(self) -> bool:
        """Connected AND heard from lately. The extension pings every 20 s;
        a socket that has gone quiet for STALE_AFTER_S (the laptop slept,
        Chrome froze, the network dropped without a goodbye) is treated as
        gone, so no work is handed to a Chrome that will never answer."""
        if self._send is None:
            return False
        return (time.time() - (self.last_seen or 0)) < STALE_AFTER_S

    async def wait_connected(self, timeout: Optional[float] = None) -> bool:
        """True once an extension is connected, waiting up to `timeout`
        seconds (default RECONNECT_GRACE_S) for one to come back.

        WHY: the extension drops and re-opens its connection for a few
        seconds whenever it is reloaded or its settings are saved. A run
        started in that gap used to be refused as "not connected" although
        the Chrome was back a moment later."""
        if self.connected:
            return True
        wait = RECONNECT_GRACE_S if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, wait)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            if self.connected:
                return True
        return self.connected

    # A single Bridge is a hub of one, so code written for several Chromes
    # (the runners) also runs against one (the tests' Bridge()).
    def chromes(self) -> "list[Bridge]":
        return [self] if self.connected else []

    def get(self, name: str = "") -> "Bridge":
        return self

    def status(self) -> dict:
        """What /extension/status reports. Never includes the token."""
        return {
            "name": self.name,
            "connected": self.connected,
            "extension_version": self.info.get("version", ""),
            "browser": self.info.get("userAgent", ""),
            "connected_at": self.connected_at or None,
            "last_seen": self.last_seen or None,
            "open_tabs": len(self._tab_handlers),
        }

    async def attach(self, send: Callable[[str], Any], close: Callable[[], Any],
                     info: dict) -> int:
        """Adopt a freshly authenticated connection. Returns its number, which
        `detach` needs so a late close of an OLD socket cannot unplug the new
        one."""
        if self._close is not None:
            old_close = self._close
            self._drop("replaced by a newer extension connection")
            try:
                await old_close()
            except Exception:
                pass
        self._connection_no += 1
        self._send, self._close = send, close
        self.info = dict(info or {})
        self.connected_at = self.last_seen = time.time()
        who = f" as {self.name!r}" if self.name else ""
        log.info(f"Chrome extension connected{who} (v{self.info.get('version', '?')})")
        return self._connection_no

    def detach(self, connection_no: int, why: str = "extension disconnected") -> None:
        if connection_no != self._connection_no or self._send is None:
            return
        self._drop(why)
        who = f" {self.name!r}" if self.name else ""
        log.warning(f"Chrome extension{who} disconnected: {why}")

    def _drop(self, why: str) -> None:
        self._send = self._close = None
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(ExtensionDisconnected(why))
        handlers, self._tab_handlers = self._tab_handlers, {}
        for tab_id, handler in handlers.items():
            try:
                handler({"event": "closed", "tabId": tab_id, "reason": why})
            except Exception:
                pass

    # -------------------------------------------------------------- traffic

    async def call(self, cmd: str, timeout: Optional[float] = None, **params: Any) -> Any:
        """Send one command and wait for its answer."""
        send = self._send
        if send is None:
            who = f" in the Chrome named {self.name!r}" if self.name else ""
            raise ExtensionDisconnected(
                f"the Brand-Intel Chrome extension{who} is not connected -- open that "
                "Chrome and check the extension shows ON")
        msg_id = next(self._ids)
        wait = timeout if timeout is not None else settings.extension_call_timeout_sec
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        try:
            try:
                await send(json.dumps({"id": msg_id, "cmd": cmd, **params}))
            except Exception as e:
                raise ExtensionDisconnected(f"could not reach the extension: {type(e).__name__}: {e}") from e
            return await asyncio.wait_for(fut, timeout=wait)
        except asyncio.TimeoutError:
            raise ExtensionTimeout(f"extension did not answer {cmd!r} within {wait:.0f}s") from None
        finally:
            self._pending.pop(msg_id, None)

    def feed(self, raw: str) -> None:
        """One frame from the extension: an answer, or an event."""
        self.last_seen = time.time()
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            log.warning("extension sent a frame that is not JSON -- ignored")
            return
        if not isinstance(msg, dict):
            return
        if "id" in msg and "event" not in msg:
            fut = self._pending.get(msg.get("id"))
            if fut is None or fut.done():
                return
            if msg.get("ok"):
                fut.set_result(msg.get("result"))
            else:
                fut.set_exception(ExtensionError(str(msg.get("error") or "extension command failed")))
            return
        event = msg.get("event")
        if event == "ping":
            return
        tab_id = msg.get("tabId")
        handler = self._tab_handlers.get(tab_id) if tab_id is not None else None
        if handler is not None:
            try:
                handler(msg)
            except Exception as e:  # a broken handler must not kill the socket
                log.warning(f"extension event handler failed: {type(e).__name__}: {e}")
            if event == "closed":
                self._tab_handlers.pop(tab_id, None)

    def on_tab(self, tab_id: int, handler: EventHandler) -> None:
        self._tab_handlers[tab_id] = handler

    def off_tab(self, tab_id: int) -> None:
        self._tab_handlers.pop(tab_id, None)


class BridgeHub:
    """Every connected Chrome, by name. SEVERAL CHROME PROFILES, SEVERAL
    ACCOUNTS: each Chrome profile with the extension installed is its own
    login on each platform, so each becomes one more worker -- discovery
    splits its keywords across them and analysis its profiles, the way the
    main tool spreads work across pooled accounts.

    Code that only ever needs "a Chrome" (an older caller, a status check)
    still works: `connected`, `call` and `info` speak for the first one."""

    def __init__(self) -> None:
        self._chromes: dict[str, Bridge] = {}

    def chromes(self) -> list[Bridge]:
        """The connected ones, in name order (a stable worker order)."""
        return [b for _, b in sorted(self._chromes.items()) if b.connected]

    def get(self, name: str = "") -> Bridge:
        """The Chrome called `name`; a disconnected stand-in when there is
        none, so a caller gets a loud ExtensionDisconnected, never a None."""
        if name in self._chromes:
            return self._chromes[name]
        live = self.chromes()
        if not name and live:
            return live[0]
        return Bridge(name)

    @property
    def connected(self) -> bool:
        return bool(self.chromes())

    async def wait_connected(self, timeout: Optional[float] = None) -> bool:
        """True once ANY Chrome is connected (see Bridge.wait_connected)."""
        if self.connected:
            return True
        wait = RECONNECT_GRACE_S if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, wait)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            if self.connected:
                return True
        return self.connected

    @property
    def info(self) -> dict:
        live = self.chromes()
        return live[0].info if live else {}

    async def call(self, cmd: str, timeout: Optional[float] = None, **params: Any) -> Any:
        return await self.get().call(cmd, timeout=timeout, **params)

    async def attach(self, send: Callable[[str], Any], close: Callable[[], Any],
                     info: dict) -> "tuple[Bridge, int]":
        """A Chrome said hello: adopt it under its name. Same name again
        (that profile reloaded its extension) replaces its old connection."""
        name = _clean_name((info or {}).get("name"))
        chrome = self._chromes.get(name)
        if chrome is None:
            chrome = self._chromes[name] = Bridge(name)
        return chrome, await chrome.attach(send, close, info)

    def status(self) -> dict:
        live = self.chromes()
        first = live[0].status() if live else Bridge().status()
        return {**first, "connected": bool(live),
                "chromes": [b.status() for _, b in sorted(self._chromes.items())]}


def _clean_name(raw: Any) -> str:
    """A Chrome's name as shown in logs and keys: printable, short, and
    "Chrome" when it gave none (an extension older than 0.3.0)."""
    text = " ".join(str(raw or "").split())[:40]
    text = "".join(ch for ch in text if ch.isalnum() or ch in " -_.")
    return text.strip() or "Chrome"


# The process-wide hub. One backend process (run.py runs a single worker on
# purpose), any number of Chrome profiles.
bridge = BridgeHub()


def extension_platforms() -> set[str]:
    """Platform ids configured to run through the extension."""
    raw = settings.browser_extension_platforms or ""
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def uses_extension(platform_id: str) -> bool:
    return (platform_id or "").lower() in extension_platforms()


def chrome_hand_over(session_item: dict) -> bool:
    """This Chrome is out (its login refused, challenged or rate-limited, or
    it could not start). True when ANOTHER Chrome is still working, so the
    keyword goes back on the queue for it -- the way a pooled account hands
    over -- instead of the whole platform stopping. The last one standing
    gets False: nobody is left, so the platform stops and the rest is owed.

    "Nobody" includes the profiles this round was not using: `peers["spare"]`
    (set by the lease, extension/leases.py) counts other connected profiles
    not yet stopped on this platform -- one busy with another client
    included, since the sweep waits for it to come free."""
    peers = session_item.get("peers")
    if not isinstance(peers, dict):
        return False
    spare = int(peers.get("spare", 0) or 0)
    if peers.get("out_" + str(session_item.get("chrome"))):
        return peers.get("alive", 0) > 0 or spare > 0
    peers["out_" + str(session_item.get("chrome"))] = True
    peers["alive"] = max(0, int(peers.get("alive", 1)) - 1)
    return peers["alive"] > 0 or spare > 0
