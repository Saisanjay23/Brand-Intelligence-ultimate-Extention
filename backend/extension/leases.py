"""Which client each Chrome profile is working for.

ONE PROFILE, ONE CLIENT AT A TIME. Several Chrome profiles are several
people. Two clients' sweeps driving the same profile at once would put two
people's work into one browser (two worker tabs, two typing rhythms, double
the rate), so every profile is LEASED to one client at a time:

  * Each client has a HOME profile, chosen once and kept (session/
    chrome_homes.json), spread evenly across the profiles. The same account
    keeps searching the same client, run after run.
  * A sweep takes its home when that is free, else any free profile, else a
    profile another client only BORROWED (below). It never takes a profile
    another client is working on as its own.
  * BORROWING. While nobody else needs them, a client also borrows every
    idle profile, so a lone client still finishes fast. A borrowed profile is
    given back the moment another client asks: its worker finishes the
    keyword in its hands and stops (`still_mine`), and the keywords left stay
    queued for the client's other profiles.
  * The Scheduler, while it still has clients queued, sets `hold_back`: no
    borrowing, so each queued client finds a free profile of its own.

FAILOVER. A profile logged out of a platform is marked out for that platform
in the sweep's `peers` (bridge.chrome_hand_over). The sweep then asks for
another profile: a free one at once, or it WAITS for one to come free (up to
`extension_chrome_wait_minutes`) instead of leaving the keywords unsearched.
Only when no profile can take them do they end up owed, by name, for the
Scheduler's gap-closing lap.

In-process state, like the bridge itself: run.py runs one worker on purpose.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from backend.config.settings import settings
from backend.shared.logging import get_logger

log = get_logger("extension.leases")

# How often a waiting sweep looks again, besides being woken by a release.
_POLL_S = 2.0


@dataclass
class _Hold:
    holder: str
    borrowed: bool


class ChromeLeases:
    def __init__(self, homes_path: Optional[Path] = None) -> None:
        self._holds: dict[str, _Hold] = {}
        self._users: dict[str, int] = {}
        self._waiting: dict[str, int] = {}
        self._homes: Optional[dict[str, str]] = None
        self._homes_path = homes_path
        self._event: Optional[asyncio.Event] = None
        # Set by the Scheduler while clients are still queued behind the ones
        # running: a profile left idle now is about to be some client's own.
        self.hold_back = False

    # ------------------------------------------------------------- homes

    def _path(self) -> Path:
        return self._homes_path or (Path(settings.session_blob_path) / "chrome_homes.json")

    def homes(self) -> dict[str, str]:
        if self._homes is None:
            try:
                raw = json.loads(self._path().read_text(encoding="utf-8"))
                self._homes = {str(k): str(v) for k, v in raw.items() if v} \
                    if isinstance(raw, dict) else {}
            except (FileNotFoundError, ValueError, OSError):
                self._homes = {}
        return self._homes

    def _save_homes(self) -> None:
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.homes(), indent=1, sort_keys=True),
                            encoding="utf-8")
        except OSError as e:
            # Bookkeeping: the sweep goes on, the home is simply chosen again.
            log.warning(f"could not save Chrome homes: {type(e).__name__}: {e}")

    def home_for(self, holder: str, names: Iterable[str]) -> str:
        """This client's home profile, assigning one (the profile with the
        fewest clients so far) the first time. Kept when that profile is not
        connected today: it is still the home, the sweep just runs elsewhere
        until it is back."""
        names = sorted(set(names))
        homes = self.homes()
        if not holder or holder.startswith("~"):
            return ""
        if holder in homes:
            return homes[holder]
        if not names:
            return ""
        load = {n: 0 for n in names}
        for home in homes.values():
            if home in load:
                load[home] += 1
        pick = min(names, key=lambda n: (load[n], n))
        homes[holder] = pick
        self._save_homes()
        log.info(f"client {holder!r}: home Chrome profile is {pick!r}")
        return pick

    def set_home(self, holder: str, name: str) -> None:
        """Pin a client to a profile (or clear it with an empty name, so the
        next sweep picks again)."""
        homes = self.homes()
        if name:
            homes[holder] = name
        else:
            homes.pop(holder, None)
        self._save_homes()

    # ------------------------------------------------------------ leases

    def _wake(self) -> None:
        if self._event is not None:
            self._event.set()

    def holder_of(self, name: str) -> str:
        hold = self._holds.get(name)
        return hold.holder if hold else ""

    def still_mine(self, holder: str, name: str) -> bool:
        """Asked by a worker before it takes its next keyword. False once the
        profile was handed to another client (it was only borrowed) or the
        lease ended: the worker stops with nothing in its hands."""
        if not holder:
            return True             # a caller that does not lease (old path)
        hold = self._holds.get(name)
        return bool(hold and hold.holder == holder)

    def _others_waiting(self, holder: str) -> bool:
        return any(n > 0 for h, n in self._waiting.items() if h != holder)

    def take(self, holder: str, candidates: Iterable[str], preferred: str = "") -> list[str]:
        """The profiles `holder` may work in now, out of `candidates` (the
        connected ones this sweep has not marked out). Never waits. Empty when
        every candidate is another client's own."""
        candidates = sorted(set(candidates))
        mine = [c for c in candidates if self.holder_of(c) == holder]
        if not any(not self._holds[c].borrowed for c in mine):
            home = self.home_for(holder, candidates) if holder else ""
            order = [c for c in (preferred, home) if c and c in candidates] + candidates
            # None, not "": a Chrome with no name of its own is called "".
            pick = next((c for c in order if c in mine), None)
            if pick is None:
                pick = next((c for c in order if c not in self._holds), None)
            if pick is None:
                # A profile another client only borrowed: taken back now; its
                # worker there stops after the keyword in its hands.
                pick = next((c for c in order
                             if c in self._holds and self._holds[c].borrowed), None)
                if pick is not None:
                    log.info(f"Chrome {pick!r}: handed from {self.holder_of(pick)!r} "
                             f"(borrowed) to {holder!r}")
            if pick is None:
                return []
            self._holds[pick] = _Hold(holder, False)
            if pick not in mine:
                mine.append(pick)
        if not self.hold_back and not self._others_waiting(holder):
            for c in candidates:
                if c not in self._holds:
                    self._holds[c] = _Hold(holder, True)
                    mine.append(c)
        return sorted(mine)

    async def wait_take(
        self, holder: str, candidates: Callable[[], list[str]], *,
        preferred: str = "", cancelled: Callable[[], bool] = lambda: False,
        on_wait: Optional[Callable[[str], None]] = None,
        wait_s: Optional[float] = None,
    ) -> list[str]:
        """`take`, waiting for a profile to come free when every candidate is
        busy with another client. [] when there is no candidate at all, on
        cancel, or once the wait runs out."""
        if self._event is None:
            self._event = asyncio.Event()
        wait = (settings.extension_chrome_wait_minutes * 60.0) if wait_s is None else wait_s
        deadline = time.monotonic() + max(0.0, wait)
        said = False
        self._waiting[holder] = self._waiting.get(holder, 0) + 1
        try:
            while True:
                names = candidates()
                if not names:
                    return []
                got = self.take(holder, names, preferred)
                if got or cancelled() or time.monotonic() >= deadline:
                    return got
                if all(self._waiting.get(self.holder_of(n), 0) > 0 for n in names):
                    # EVERY PROFILE'S CLIENT IS WAITING TOO (each logged out of
                    # what the other needs): nobody would ever let go. Give up
                    # now; the work is owed and the gap-closing lap, which runs
                    # once these sweeps have ended, comes back for it.
                    log.warning(f"client {holder!r}: every Chrome profile belongs to a "
                                "client that is itself waiting -- not waiting")
                    return []
                if not said:
                    said = True
                    busy = ", ".join(f"{n!r} ({self.holder_of(n)})" for n in names)
                    msg = f"waiting for a free Chrome profile -- all busy: {busy}"
                    log.info(f"client {holder!r}: {msg}")
                    if on_wait:
                        on_wait(msg)
                self._event.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._event.wait(), timeout=_POLL_S)
        finally:
            self._waiting[holder] -= 1
            if self._waiting[holder] <= 0:
                self._waiting.pop(holder, None)

    def release(self, holder: str) -> None:
        gone = [c for c, h in self._holds.items() if h.holder == holder]
        for c in gone:
            del self._holds[c]
        if gone:
            self._wake()

    @contextlib.asynccontextmanager
    async def use(self, holder: str):
        """Held around one platform's sweep. Every platform of one client
        shares the client's profiles; the last one to finish gives them back."""
        self._users[holder] = self._users.get(holder, 0) + 1
        try:
            yield self
        finally:
            self._users[holder] -= 1
            if self._users[holder] <= 0:
                self._users.pop(holder, None)
                self.release(holder)

    def status(self) -> dict:
        return {
            "leases": {c: {"client": h.holder, "borrowed": h.borrowed}
                       for c, h in sorted(self._holds.items())},
            "homes": dict(sorted(self.homes().items())),
            "hold_back": self.hold_back,
        }


chrome_leases = ChromeLeases()


def holder_for(group_id: str, job_id: str = "") -> str:
    """Who a job leases for: its client, so a client's discovery and analysis
    share one profile. A job with no client gets a private key ('~' marks
    it: no home is kept for it)."""
    return str(group_id or "") or f"~{job_id}"
