"""Quick Discovery & Analysis: the full tool, with no client, for one day.

    POST   /quick/searches                    create a quick search (and sweep, if keywords given)
    GET    /quick/searches                    every live quick search
    GET    /quick/searches/{id}               one
    POST   /quick/searches/{id}/discovery     run another sweep inside it
    DELETE /quick/searches/{id}               stop its jobs, delete it and all its data

    POST   /quick/analysis/jobs               analyse pasted URLs inside a quick search
    POST   /quick/discovery/profiles/analyse  analyse its validated profiles

    ...and EVERY OTHER /discovery and /analysis endpoint, mirrored under
    /quick with identical behaviour: reading and filtering the cards,
    validate/reject, mark original, delete, coverage, job polling and
    cancel, saved analysis results, screenshots, export.

WHAT AN ANALYST GETS. Type keywords, pick platforms and per-platform
limits, press Start -- no client record, no saved keyword groups. The
sweep runs on the same engines a client sweep does, the cards come back
into the same grid, and validated profile URLs go to analysis the same
way (or are copied out and pasted in). Everything lives for 24 hours, or
until the analyst deletes the search.

HOW IT STAYS APART FROM CLIENT DATA. Every request under /quick runs in the
QUICK STORAGE SCOPE (backend/database/storage_scope.py), so the very same
repository functions read and write `quick_profiles`,
`quick_analysis_results` and friends instead of the client collections --
and every job started here carries that scope with it for its whole life.
The discovery and analysis engines are not modified or forked: they cannot
tell a quick search from a client, which is exactly why a quick search has
all of their features. The middleware scopes the request; the job starts
below also scope themselves explicitly, so isolation never rests on one
mechanism alone.

ONE SWEEP AT A TIME PER SEARCH. A second Start while the first sweep is
still running is refused (409), the same rule the client pages follow --
two sweeps on one result set would fight over the same accounts.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Path, status
from pydantic import BaseModel, Field

from backend.api import analysis as analysis_api
from backend.api import discovery as discovery_api
from backend.api.analysis import StartAnalysis, StartAnalysisAccepted
from backend.api.discovery import AnalyseValidated, StartDiscoveryAccepted
from backend.api.models import Cap, Platform
from backend.database import storage_scope
from backend.database.repositories import quick_repository as quick_db
from backend.discovery.runner import _TERMINAL as _DISCOVERY_TERMINAL
from backend.discovery.runner import discovery_runner
from backend.services import quick_cleanup
from backend.shared.errors import (ConflictError, DomainError, NotFoundError,
                                   StorageUnavailableError, ValidationError)
from backend.shared.logging import get_logger

log = get_logger("api.quick")

router = APIRouter(prefix="/quick", tags=["quick"])

# A sanity ceiling on how many quick searches can be alive at once. Each
# one is a day of storage and potentially a sweep; nobody needs hundreds.
MAX_LIVE_SEARCHES = 100
MAX_KEYWORDS_PER_TYPE = 100
MAX_KEYWORD_LEN = 200
FACEBOOK_TABS = ("people", "pages", "groups")

# One lock per search id, so two Start clicks that arrive together cannot
# both see "nothing running" and launch two sweeps.
_start_locks: dict[str, asyncio.Lock] = {}


# ------------------------------------------------------------- middleware

class QuickScopeMiddleware:
    """Puts every /quick/... request in the quick storage scope.

    Pure ASGI rather than `BaseHTTPMiddleware`: the downstream app runs in
    this same task, so the scope set here is the scope the route sees, and
    it is reset the moment the request is done. Anything the route starts
    (a sweep, an analysis) inherits the scope for its own whole life."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and str(scope.get("path") or "").startswith("/quick/"):
            token = storage_scope.enter(storage_scope.QUICK)
            try:
                await self.app(scope, receive, send)
            finally:
                storage_scope.leave(token)
            return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------- requests

class QuickSweepSettings(BaseModel):
    """What to search and how much of it. Same meaning as the fields of the
    same names on POST /discovery/jobs -- passed straight through."""

    individual_keywords: list[str] = Field(
        default_factory=list, max_length=MAX_KEYWORDS_PER_TYPE,
        description="Person / executive names.")
    domain_keywords: list[str] = Field(
        default_factory=list, max_length=MAX_KEYWORDS_PER_TYPE,
        description="Brand / domain terms.")
    platforms: Optional[list[Platform]] = Field(
        None, description="Omit (or empty) for every platform that can be swept now.")
    max_results: Cap = Field(0, description="Blanket per-keyword cap. 0 = no cap.")
    max_seconds: Optional[float] = Field(None, gt=0, le=24 * 3600)
    platform_limits_individual: dict[str, Cap] = Field(
        default_factory=dict, description="platform -> max results per person keyword.")
    platform_limits_domain: dict[str, Cap] = Field(
        default_factory=dict, description="platform -> max results per brand keyword.")
    platform_tab_limits: dict[str, dict[str, dict[str, Cap]]] = Field(default_factory=dict)
    facebook_tabs: list[str] = Field(
        default_factory=list, description="people/pages/groups; empty = all three.")


class StartQuickSearch(QuickSweepSettings):
    name: str = Field("", max_length=120, description="A label. Defaults to the keywords.")


# --------------------------------------------------------------- responses

class QuickSearchCounts(BaseModel):
    profiles: int = Field(0, description="Discovered profiles held by this search.")
    analysed: int = Field(0, description="Saved analysis readings held by this search.")


class QuickSearch(BaseModel):
    id: str = Field(..., description="Use as `group_id` for discovery and `org_id` for "
                                     "analysis under /quick.")
    name: str
    individual_keywords: list[str]
    domain_keywords: list[str]
    platforms: Optional[list[str]] = None
    max_results: int = 0
    max_seconds: Optional[float] = None
    platform_limits_individual: dict[str, int] = Field(default_factory=dict)
    platform_limits_domain: dict[str, int] = Field(default_factory=dict)
    platform_tab_limits: dict[str, dict[str, dict[str, int]]] = Field(default_factory=dict)
    facebook_tabs: list[str] = Field(default_factory=list)
    created_at: str
    expires_at: str
    seconds_left: int = Field(..., description="Until this search and its data are deleted.")
    last_discovery_job_id: str = ""
    discovery_status: str = Field(
        "", description="Latest sweep: \"\" (never swept), queued, running, done, "
                        "cancelled, failed -- or `interrupted` when the server restarted "
                        "while it ran (results found before that are kept).")
    last_analysis_job_id: str = ""
    counts: QuickSearchCounts = Field(default_factory=QuickSearchCounts)


class QuickSearchCreated(BaseModel):
    search: QuickSearch
    discovery: Optional[StartDiscoveryAccepted] = Field(
        None, description="The sweep that was started, when keywords were given.")


class QuickSearchList(BaseModel):
    items: list[QuickSearch]
    retention_hours: int = quick_db.RETENTION_HOURS


class DeleteQuickSearchResult(BaseModel):
    deleted: bool
    removed: dict[str, int] = Field(default_factory=dict,
                                    description="Documents removed, by collection.")


# ----------------------------------------------------------------- helpers

def _clean_terms(terms: list[str], label: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in terms:
        t = " ".join(str(t or "").split())
        if not t:
            continue
        if len(t) > MAX_KEYWORD_LEN:
            raise ValidationError(f"{label}: {t[:40]!r}... is longer than {MAX_KEYWORD_LEN} characters")
        if t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append(t)
    return out


def _settings(body: QuickSweepSettings) -> dict:
    """The request -> exactly the options discovery_runner.start takes."""
    tabs = [t.strip().lower() for t in body.facebook_tabs if t and t.strip()]
    bad = [t for t in tabs if t not in FACEBOOK_TABS]
    if bad:
        raise ValidationError(f"facebook_tabs: unknown tab(s) {bad} -- use people, pages, groups")
    return dict(
        individual_keywords=_clean_terms(body.individual_keywords, "individual_keywords"),
        domain_keywords=_clean_terms(body.domain_keywords, "domain_keywords"),
        platforms=[p.value for p in body.platforms] if body.platforms else None,
        max_results=body.max_results,
        max_seconds=body.max_seconds,
        platform_limits_individual={k: v for k, v in body.platform_limits_individual.items() if v},
        platform_limits_domain={k: v for k, v in body.platform_limits_domain.items() if v},
        platform_tab_limits=body.platform_tab_limits,
        facebook_tabs=list(dict.fromkeys(tabs)),
    )


def _default_name(opts: dict) -> str:
    terms = opts["individual_keywords"] + opts["domain_keywords"]
    if terms:
        name = ", ".join(terms[:3]) + (f" +{len(terms) - 3} more" if len(terms) > 3 else "")
        return name[:120]
    return f"Quick analysis {datetime.now(timezone.utc).strftime('%d %b %H:%M')} UTC"


def _iso(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else str(v or "")


async def _discovery_status(search: dict) -> str:
    """The latest sweep's status, honest across restarts: a job still in
    memory answers for itself; one that is gone answers with the status it
    was last seen finishing with, or `interrupted` if it never finished."""
    jid = search.get("last_discovery_job_id") or ""
    if not jid:
        return ""
    job = await discovery_runner.get(jid)
    if job is not None:
        if job.status in _DISCOVERY_TERMINAL and job.status != search.get("last_discovery_status"):
            try:
                await quick_db.note_discovery_status(search["id"], jid, job.status)
            except Exception as e:                       # noqa: BLE001 - display only
                log.warning(f"quick {search['id']}: could not note sweep status: {e}")
        return job.status
    saved = search.get("last_discovery_status") or ""
    return saved if saved in _DISCOVERY_TERMINAL else "interrupted"


async def _out(search: dict, *, with_counts: bool = True) -> QuickSearch:
    expires = search.get("expires_at")
    left = 0
    if isinstance(expires, datetime):
        left = max(0, int((expires - datetime.now(timezone.utc)).total_seconds()))
    counts = QuickSearchCounts()
    if with_counts:
        try:
            counts = QuickSearchCounts(**await quick_db.counts_for(search["id"]))
        except Exception as e:                           # noqa: BLE001
            log.warning(f"quick {search['id']}: could not count its results: {e}")
    return QuickSearch(
        id=search["id"],
        name=search.get("name") or "",
        individual_keywords=list(search.get("individual_keywords") or []),
        domain_keywords=list(search.get("domain_keywords") or []),
        platforms=search.get("platforms"),
        max_results=int(search.get("max_results") or 0),
        max_seconds=search.get("max_seconds"),
        platform_limits_individual=dict(search.get("platform_limits_individual") or {}),
        platform_limits_domain=dict(search.get("platform_limits_domain") or {}),
        platform_tab_limits=dict(search.get("platform_tab_limits") or {}),
        facebook_tabs=list(search.get("facebook_tabs") or []),
        created_at=_iso(search.get("created_at")),
        expires_at=_iso(expires),
        seconds_left=left,
        last_discovery_job_id=search.get("last_discovery_job_id") or "",
        discovery_status=await _discovery_status(search),
        last_analysis_job_id=search.get("last_analysis_job_id") or "",
        counts=counts,
    )


async def _require_search(search_id: str) -> dict:
    sid = (search_id or "").strip()
    try:
        search = await quick_db.get(sid)
    except Exception as e:                               # noqa: BLE001
        raise StorageUnavailableError(
            f"Quick searches could not be read ({type(e).__name__}) -- try again") from e
    if search is None:
        raise NotFoundError(
            "This quick search no longer exists -- it was deleted, or its "
            f"{quick_db.RETENTION_HOURS} hours are up.")
    return search


def _merged(old: list[str], new: list[str]) -> list[str]:
    seen = {t.lower() for t in old}
    return list(old) + [t for t in new if t.lower() not in seen]


async def _start_sweep(search: dict, opts: dict) -> StartDiscoveryAccepted:
    """Start one sweep for this search, in the quick scope. Refuses a
    second sweep while one is running."""
    sid = search["id"]
    if not opts["individual_keywords"] and not opts["domain_keywords"]:
        raise ValidationError("Enter at least one keyword (a person name or a brand term).")
    lock = _start_locks.setdefault(sid, asyncio.Lock())
    async with lock:
        fresh = await _require_search(sid)
        last = fresh.get("last_discovery_job_id") or ""
        if last:
            running = await discovery_runner.get(last)
            if running is not None and running.status not in _DISCOVERY_TERMINAL:
                raise ConflictError(
                    "A sweep is already running in this quick search. Wait for it to "
                    "finish, or stop it, before starting another.")
        try:
            with storage_scope.use(storage_scope.QUICK):
                job, skipped = await discovery_runner.start(group_id=sid, **opts)
        except DomainError:
            raise
        except Exception as e:                           # noqa: BLE001
            log.error(f"quick {sid}: sweep could not start: {type(e).__name__}: {e}")
            raise StorageUnavailableError(
                f"The sweep could not be started ({type(e).__name__}: {e}). Try again.") from e
        try:
            await quick_db.record_job(
                sid, "discovery", job.id, status=job.status,
                extra={
                    "individual_keywords": _merged(fresh.get("individual_keywords") or [],
                                                   opts["individual_keywords"]),
                    "domain_keywords": _merged(fresh.get("domain_keywords") or [],
                                               opts["domain_keywords"]),
                })
        except Exception as e:                           # noqa: BLE001
            # The sweep IS running and writing under this search; only the
            # bookkeeping failed. Said loudly, and the job id still goes back
            # to the caller, which is what follows it.
            log.error(f"quick {sid}: sweep {job.id} started but could not be recorded "
                      f"on the search: {type(e).__name__}: {e}")
    return StartDiscoveryAccepted(**discovery_runner.acceptance(job, skipped))


# ------------------------------------------------------------------ routes

@router.post("/searches", response_model=QuickSearchCreated,
             status_code=status.HTTP_201_CREATED,
             summary="Create a quick search (and start its sweep)")
async def create_search(body: StartQuickSearch) -> QuickSearchCreated:
    """No client needed. With keywords, the sweep starts at once across the
    chosen platforms with the chosen limits; without any, the search is an
    empty workspace for pasting URLs into Quick Analysis. Either way it --
    and everything found or analysed in it -- is deleted after 24 hours."""
    opts = _settings(body)
    if await quick_db.count_live() >= MAX_LIVE_SEARCHES:
        raise ConflictError(
            f"There are already {MAX_LIVE_SEARCHES} quick searches. Delete some you are "
            "finished with first.")
    search = await quick_db.create({"name": body.name.strip() or _default_name(opts), **opts})
    accepted: Optional[StartDiscoveryAccepted] = None
    if opts["individual_keywords"] or opts["domain_keywords"]:
        try:
            accepted = await _start_sweep(search, opts)
        except Exception:
            # No ghost search left behind by a sweep that never started.
            try:
                await quick_db.delete(search["id"])
            except Exception as e:                       # noqa: BLE001
                log.warning(f"quick {search['id']}: could not roll back: {e}")
            raise
    fresh = await quick_db.get(search["id"]) or search
    return QuickSearchCreated(search=await _out(fresh), discovery=accepted)


@router.get("/searches", response_model=QuickSearchList, summary="Every live quick search")
async def list_searches() -> QuickSearchList:
    try:
        searches = await quick_db.list_live()
    except Exception as e:                               # noqa: BLE001
        raise StorageUnavailableError(
            f"Quick searches could not be read ({type(e).__name__}) -- try again") from e
    return QuickSearchList(items=[await _out(s) for s in searches])


@router.get("/searches/{search_id}", response_model=QuickSearch, summary="One quick search")
async def get_search(search_id: str = Path(..., min_length=1, max_length=64)) -> QuickSearch:
    return await _out(await _require_search(search_id))


@router.post("/searches/{search_id}/discovery", response_model=StartDiscoveryAccepted,
             status_code=status.HTTP_202_ACCEPTED,
             summary="Run another sweep inside a quick search")
async def run_discovery(
    body: QuickSweepSettings,
    search_id: str = Path(..., min_length=1, max_length=64),
) -> StartDiscoveryAccepted:
    """Results land in the same search, deduplicated against what it
    already holds, exactly like re-running a client's sweep. Does NOT
    extend the search's 24 hours."""
    search = await _require_search(search_id)
    return await _start_sweep(search, _settings(body))


@router.delete("/searches/{search_id}", response_model=DeleteQuickSearchResult,
               summary="Delete a quick search and everything in it")
async def delete_search(
    search_id: str = Path(..., min_length=1, max_length=64),
) -> DeleteQuickSearchResult:
    """Irreversible: stops its running jobs, then deletes every profile,
    triage decision, coverage record and analysis reading it holds."""
    search = await _require_search(search_id)
    removed = await quick_cleanup.remove(search, why="deleted by analyst")
    _start_locks.pop(search["id"], None)
    return DeleteQuickSearchResult(deleted=True, removed=removed)


# ------------------------------------------- job starts that must be recorded
#
# These two start analysis jobs. They run the normal endpoint unchanged,
# but first check the search is still alive and afterwards file the job
# under it -- so deleting the search can stop the job.

@router.post("/analysis/jobs", response_model=StartAnalysisAccepted,
             status_code=status.HTTP_202_ACCEPTED,
             summary="Analyse pasted URLs inside a quick search")
async def start_analysis(body: StartAnalysis) -> StartAnalysisAccepted:
    """Same as POST /analysis/jobs. `org_id` must be the quick search id."""
    search = await _require_search(body.org_id)
    with storage_scope.use(storage_scope.QUICK):
        accepted = await analysis_api.start_analysis(body)
    await _record_analysis(search["id"], accepted.job_id)
    return accepted


@router.post("/discovery/profiles/analyse", response_model=StartAnalysisAccepted,
             status_code=status.HTTP_202_ACCEPTED,
             summary="Analyse a quick search's validated profiles")
async def analyse_validated(body: AnalyseValidated) -> StartAnalysisAccepted:
    """Same as POST /discovery/profiles/analyse. `group_id` must be the
    quick search id."""
    search = await _require_search(body.group_id)
    with storage_scope.use(storage_scope.QUICK):
        accepted = await discovery_api.analyse_validated(body)
    await _record_analysis(search["id"], accepted.job_id)
    return accepted


async def _record_analysis(search_id: str, job_id: str) -> None:
    try:
        await quick_db.record_job(search_id, "analysis", job_id)
    except Exception as e:                               # noqa: BLE001
        log.error(f"quick {search_id}: analysis {job_id} started but could not be "
                  f"recorded on the search: {type(e).__name__}: {e}")


# ------------------------------------------------- everything else, mirrored

# (path, method) pairs NOT mirrored: each is replaced by a quick-specific
# route above, or -- for POST /discovery/jobs -- by /quick/searches, which
# is how a quick sweep starts. The durable, restart-resumable start that
# endpoint offers is deliberately not available here: a resumed job would
# come back up OUTSIDE the quick scope and write into client collections.
_NOT_MIRRORED = {
    ("/discovery/jobs", "POST"),
    ("/discovery/profiles/analyse", "POST"),
    ("/analysis/jobs", "POST"),
}


def _mirror(source: APIRouter) -> APIRouter:
    kept = APIRouter()
    for route in source.routes:
        methods = getattr(route, "methods", None) or set()
        path = getattr(route, "path", "")
        if any((path, m) in _NOT_MIRRORED for m in methods):
            continue
        kept.routes.append(route)
    return kept


mirror_router = APIRouter(prefix="/quick")
mirror_router.include_router(_mirror(discovery_api.router), tags=["quick"])
mirror_router.include_router(_mirror(analysis_api.router), tags=["quick"])
