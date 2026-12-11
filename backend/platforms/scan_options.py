"""How a scan/sweep is run, the configuration every platform adapter's
constructor takes.

Lives here rather than inside `analysis` or `discovery` because it is a
shared parameter type used by every caller that constructs an adapter:
the analysis module's job runner, the sessions module's on-demand health
check, and the CLI alike. Ported unchanged from `backend/core/options.py`
and `backend/core/discovery_options.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional



# STOPPING A RUN THAT IS ALREADY INSIDE A PAGE LOAD.
#
# Cancelling used to be checked only BETWEEN units of work -- between
# keywords, between tabs, between URLs. That is the right place to decide
# whether to start the next one, and completely useless for stopping the one
# already running: a single Facebook sweep can hold the loop for its whole
# `max_seconds` ceiling plus a resolve phase, so "Stop" was accepted
# instantly by the API, reported as cancelling in the UI, and then did
# nothing observable for up to a quarter of an hour. To the analyst that is
# a broken button.
#
# `cancel` carries the SAME `asyncio.Event` the job owns down into the
# adapter, so a long-running engine can check it at its own natural
# checkpoints (every scroll, before each page visit) and put the work down
# between them. Optional and defaulted to None: an adapter that never looks
# at it behaves exactly as before, and the hard task-cancel backstop in each
# runner covers whatever a cooperative check cannot reach.
def cancelled(args) -> bool:
    """Has the job that owns this run asked it to stop?

    Reads via getattr because adapters are documented as taking a
    "ScanOptions-shaped object", not necessarily a ScanOptions -- and
    tolerates a plain bool or a callable in that slot as well as an Event,
    so a caller (or a test) can signal a stop without building one.
    """
    flag = getattr(args, "cancel", None)
    if flag is None:
        return False
    if isinstance(flag, bool):
        return flag
    is_set = getattr(flag, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(flag() if callable(flag) else flag)


@dataclass
class ScanOptions:
    evidence: Optional[str] = None  # GridFS key prefix for screenshots; disables asset blocking
    ephemeral_screenshot: bool = False  # If True, captures screenshot and puts in row.screenshot_bytes instead of DB
    headful: bool = False
    timeout: int = 45  # per-navigation, seconds
    settle: float = 6.0  # cap on waiting for the profile payload
    delay: float = 2.5  # between profiles, jittered
    scrolls: int = 0  # newest post is in the first render
    concurrency: int = 1  # >1 is faster and more conspicuous
    keep_going: bool = False  # continue past a checkpoint
    # Let the session look at the platform's home feed before starting work
    # (see stealth/browser.py::Session._warmup). True for real sweeps, which
    # is what every engine gets by default; the session HEALTH CHECK passes
    # False, because a probe that warms first pays for two page loads to
    # answer one question and puts an extra visit on an account that is
    # already suspected of being unwell.
    warmup: bool = True
    # The owning job's stop signal -- see `cancelled` above.
    cancel: Optional[Any] = None


def captures_screenshot(args) -> bool:
    """Will this run take an evidence screenshot at all?

    True for BOTH ways of capturing one: persisted to GridFS (`evidence`)
    or held in memory (`ephemeral_screenshot`). Every browser platform's
    Scraper uses this to decide whether images may load, and it must cover
    both -- the stealth session blocks images by default (see
    stealth/browser.py), so a capture taken with them blocked is a
    screenshot of black boxes, which is worthless as evidence of what a
    profile actually looked like.

    This checked `evidence` alone until the analysis tool moved to
    memory-only results: it passes `evidence=None` precisely so nothing
    reaches GridFS, and every screenshot it took came back with the avatar
    and page imagery blacked out.

    Reads via getattr because adapters are documented as taking a
    "ScanOptions-shaped object", not necessarily a ScanOptions.
    """
    return bool(
        getattr(args, "evidence", None)
        or getattr(args, "ephemeral_screenshot", False)
    )


@dataclass
class DiscoveryOptions:
    """Separate from ScanOptions because the two phases tune against
    different limits: analysis is paced to protect the session on repeated
    profile visits, discovery is paced by how fast the platform hands over
    the next results page."""

    headful: bool = False
    timeout: int = 45
    # Same meaning as ScanOptions.warmup above: discovery sweeps warm, the
    # health check does not.
    warmup: bool = True
    # The network/GraphQL response is the primary data source on every
    # platform that has one (run_strategies tries "network:..." before
    # "dom:...", see each engine's sweep(), shared/extraction.py); DOM
    # only stands in when the network payload comes up completely empty.
    # These three numbers are what stand between "the response was just
    # slow" and "gave up and fell back to DOM (or stopped) too early",
    # raised from 12/6/3 specifically to make missing a real response as
    # unlikely as practical, since a sweep that never captures it either
    # falls back to the weaker DOM read or reports fewer results than
    # actually exist. Still bounded (not infinite): discovery_max_seconds
    # (default 300s/sweep) is the real backstop against a sweep hanging.
    settle: float = 14.0  # cap on waiting for the first results render
    page_wait: float = 7.0  # cap on waiting for one more results page
    patience: int = 4  # scrolls with no new ids before calling it stalled
    concurrency: int = 2  # keyword sweeps in flight at once
    progress_every: int = 5  # log a progress line every N result pages
    # Median seconds between one keyword sweep and the next on one session.
    # Read by stealth/browser.py::Session.pause() exactly as ScanOptions.delay
    # is for analysis -- 0 leaves pause() on its own BASE median rather than
    # disabling it. Set from settings.discovery_delay_sec by the runner.
    delay: float = 0.0

    # Caps. People search is effectively unbounded on some platforms, so a
    # sweep needs a stop somewhere. Hitting any cap marks the sweep
    # INCOMPLETE rather than pretending the results ran out.
    max_results: int = 0  # 0 = no cap
    max_pages: int = 0  # 0 = no cap
    # Mirrors settings.discovery_max_seconds -- this dataclass default is
    # only what a caller gets that never passes max_seconds at all (the
    # live path, discovery/runner.py, always sets one explicitly from
    # settings). See that setting's own comment for why 900, not 300.
    max_seconds: float = 900  # per sweep; 0 = no cap

    # The owning job's stop signal -- see `cancelled` above. This is what
    # lets Stop interrupt a sweep mid-pagination instead of only being
    # noticed once the whole sweep has run its course.
    cancel: Optional[Any] = None

    # NO-MISS INCREMENTAL SWEEPS -- see `cap_reached` below. `known` holds
    # the identifiers (entity id, username, URL; lower-cased) of profiles
    # the client already has on this platform. With `cap_counts_new` set,
    # those do not count towards `max_results`; `max_total` bounds the
    # sweep's whole length instead (0 = no bound beyond the time ceiling).
    known: frozenset = frozenset()
    cap_counts_new: bool = False
    max_total: int = 0
    # The subset of `known` already stored WITH A REAL NAME. An engine that
    # visits a profile page only to recover a missing name (Facebook's
    # resolve step) skips these: the stored name stands, because a blank
    # field never overwrites a stored one (profile_repository.save).
    known_named: frozenset = frozenset()


# ------------------------------------------------- the cap counts only new
#
# WHY. People search on every platform is sorted by RELEVANCE, not by date.
# A new impersonator has few followers and little activity, so it usually
# ranks below accounts the client already has. When the cap counted every
# result, those known accounts used it up: with a cap of 200 and 200 known
# accounts above it, a new one at position 230 was never read -- and never
# would be, because the known accounts stay above it on the next run too.
# Stopping a sweep early at known results would make that worse, which is
# why this tool never does.
#
# So with `cap_counts_new` the cap counts only results the client does NOT
# have yet. A sweep reads at least as deep as it used to (never less -- a
# known result costs no cap, so nothing a full read would find is lost) and
# deeper wherever known accounts crowd the top, up to `max_total`.
#
# Every engine asks the same three questions through these helpers, so the
# rule is one rule. With `cap_counts_new` off (or no known profiles) each
# answers exactly what the old `len(x) >= max_results` / `x[:max_results]`
# did.

def normalize_url(url: str) -> str:
    """A profile URL in one comparable form: https, no www., no query or
    fragment, no trailing slash, lower-case."""
    u = str(url or "").strip().lower()
    if not u:
        return ""
    for cut in ("#", "?"):
        u = u.split(cut, 1)[0]
    u = u.replace("http://", "https://", 1)
    u = u.replace("://www.", "://", 1).replace("://m.", "://", 1)
    return u.rstrip("/")


_IDENT_FIELDS = ("entity_id", "profile_id", "username", "handle")


def idents(item: Any) -> set[str]:
    """Every identifier a result (an engine's user object, a Row, a dict or
    a bare id string) carries, normalised for matching against `known`."""
    if isinstance(item, str):
        v = item.strip().lower().lstrip("@")
        return {v} if v else set()
    get = item.get if isinstance(item, dict) else (lambda k, d=None: getattr(item, k, d))
    out: set[str] = set()
    for f in _IDENT_FIELDS:
        v = get(f, None)
        if v:
            out.add(str(v).strip().lower().lstrip("@"))
    url = get("url", None)
    if url:
        out.add(normalize_url(str(url)))
    out.discard("")
    return out


def is_known(opts: Any, item: Any) -> bool:
    """Does the client already have this result?"""
    known = getattr(opts, "known", None)
    return bool(known) and not idents(item).isdisjoint(known)


def is_known_named(opts: Any, item: Any) -> bool:
    """Is this result already stored with a real name?"""
    named = getattr(opts, "known_named", None)
    return bool(named) and not idents(item).isdisjoint(named)


def _counting_new(opts: Any) -> bool:
    return bool(getattr(opts, "cap_counts_new", False) and getattr(opts, "known", None))


def new_count(opts: Any, items: Any) -> int:
    """How many of `items` count towards the cap."""
    items = list(items)
    if not _counting_new(opts):
        return len(items)
    return sum(1 for it in items if not is_known(opts, it))


def cap_reached(opts: Any, items: Any) -> bool:
    """Has a sweep holding `items` met its result cap? False when uncapped."""
    cap = int(getattr(opts, "max_results", 0) or 0)
    if not cap:
        return False
    items = list(items)
    if not _counting_new(opts):
        return len(items) >= cap
    total = int(getattr(opts, "max_total", 0) or 0)
    return new_count(opts, items) >= cap or bool(total and len(items) >= total)


def cap_prefix(opts: Any, items: Any) -> list:
    """`items` trimmed to the cap, as a PREFIX in the order given -- so what a
    sweep streamed while running is always a prefix of what it returns.
    Counting new: cut just after the cap-th new result, and at `max_total`."""
    items = list(items)
    cap = int(getattr(opts, "max_results", 0) or 0)
    if not cap:
        return items
    if not _counting_new(opts):
        return items[:cap]
    total = int(getattr(opts, "max_total", 0) or 0)
    seen_new = 0
    end = len(items)
    for i, it in enumerate(items):
        if total and i >= total:
            end = i
            break
        if not is_known(opts, it):
            seen_new += 1
            if seen_new >= cap:
                end = i + 1
                break
    return items[:end]
