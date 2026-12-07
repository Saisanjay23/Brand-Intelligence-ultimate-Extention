"""Quick searches: one-day workspaces for discovery and analysis with no
client behind them.

    quick_searches               one document per quick search (this module)
    quick_profiles               its discovered profiles  } written by the
    quick_discovery_coverage     its keyword ledger       } normal repositories,
    quick_discovery_new_window   its New-tab boundary     } inside the quick
    quick_analysis_results       its analysis readings    } storage scope --
    quick_analysis_screenshots   their evidence images    } see storage_scope.py

A QUICK SEARCH IS THE UNIT OF LIFETIME. Everything an analyst does inside
one -- every sweep, every validation, every analysis -- is filed under its
id (`group_id` for discovery, `org_id` for analysis), and it all goes
together: when the analyst deletes the search, or 24 hours after it was
created, whichever comes first.

HOW THE DAY IS ENFORCED, three ways, because one is not enough:

  * THE SWEEPER (services/quick_cleanup.py) runs every couple of minutes,
    finds searches past `expires_at`, stops their jobs, deletes their data
    and then the search itself. This is the real mechanism.

  * EVERY READ HERE FILTERS `expires_at > now`, so an expired search stops
    existing for the UI the instant its day is up, even if the sweeper has
    not come round yet.

  * TTL BACKSTOPS. If the sweeper never ran at all (a crash loop, a bug),
    MongoDB itself still deletes the search document an hour after expiry
    and every quick profile a day after it was found, and the analysis
    store already expires its own rows. Nothing quick can outlive the
    process that was supposed to clean it up by more than about a day.

ORPHANS ARE CLEANED TOO. A sweep that was still finishing when its search
was deleted can land a few rows after the purge. `orphan_groups()` names
every group id that has data but no live search, and the sweeper deletes
those as well, so a late write cannot leave anything behind.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from pymongo import ReturnDocument

from backend.database import storage_scope
from backend.database.connection import db
from backend.shared.logging import get_logger

log = get_logger("repositories.quick")

SEARCHES = "quick_searches"

# How long a quick search and everything in it lives. The feature, in one
# number -- and the same number the analysis store already uses, so the
# two halves of a quick search can never disagree about when it ends.
RETENTION_HOURS = 24

# Prefix of every quick search id. Never a real client id (clients are
# created through /clients, which never mints this shape), and readable in
# a log line or an alert email: "quick-3f9a..." says what it is.
ID_PREFIX = "quick-"

# The quick copies of the collections the normal repositories write, and
# the field each one files a document under the search id with.
_DATA_COLLECTIONS: tuple[tuple[str, str], ...] = (
    ("profiles", "client_id"),
    ("discovery_coverage", "group_id"),
    ("discovery_new_window", "_id"),
    ("analysis_results", "org_id"),
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(v: Any) -> Any:
    """Mongo hands datetimes back naive-but-UTC (motor is not tz_aware)."""
    if isinstance(v, datetime) and v.tzinfo is None:
        return v.replace(tzinfo=timezone.utc)
    return v


def _live() -> dict:
    return {"expires_at": {"$gt": _now()}}


def new_id() -> str:
    return f"{ID_PREFIX}{secrets.token_hex(6)}"


def is_quick_id(value: str) -> bool:
    v = (value or "").strip()
    return v.startswith(ID_PREFIX) and len(v) > len(ID_PREFIX)


def _clean(doc: Optional[dict]) -> Optional[dict]:
    if doc is None:
        return None
    out = dict(doc)
    out["id"] = str(out.pop("_id", ""))
    for f in ("created_at", "expires_at", "updated_at"):
        if f in out:
            out[f] = _utc(out[f])
    return out


# ------------------------------------------------------------------ write

async def create(fields: dict) -> dict:
    """Insert a new quick search and return it. `fields` is the analyst's
    request (name, keywords, platform scope, limits); the id and the
    lifetime are decided here."""
    now = _now()
    doc = {
        **fields,
        "_id": new_id(),
        "created_at": now,
        "updated_at": now,
        "expires_at": now + timedelta(hours=RETENTION_HOURS),
        "discovery_job_ids": [],
        "analysis_job_ids": [],
        "last_discovery_job_id": "",
        "last_discovery_status": "",
        "last_analysis_job_id": "",
    }
    await db()[SEARCHES].insert_one(doc)
    return _clean(doc)  # type: ignore[return-value]


async def record_job(search_id: str, kind: str, job_id: str, *,
                     status: str = "", extra: Optional[dict] = None) -> Optional[dict]:
    """File a job under its search, so deleting the search can stop it and
    a reload can find it again. `kind` is "discovery" or "analysis"."""
    if kind not in ("discovery", "analysis"):
        raise ValueError(f"unknown job kind {kind!r}")
    sets: dict[str, Any] = {f"last_{kind}_job_id": job_id, "updated_at": _now(), **(extra or {})}
    if kind == "discovery":
        sets["last_discovery_status"] = status
    doc = await db()[SEARCHES].find_one_and_update(
        {"_id": search_id, **_live()},
        {"$set": sets, "$addToSet": {f"{kind}_job_ids": job_id}},
        return_document=ReturnDocument.AFTER,
    )
    return _clean(doc)


async def note_discovery_status(search_id: str, job_id: str, status: str) -> None:
    """Remember how the latest sweep ended. The job itself lives in memory
    and is gone after a restart; this is what lets the search still say
    "done" (or "failed") the next morning instead of "unknown"."""
    await db()[SEARCHES].update_one(
        {"_id": search_id, "last_discovery_job_id": job_id},
        {"$set": {"last_discovery_status": status}},
    )


async def delete(search_id: str) -> bool:
    res = await db()[SEARCHES].delete_one({"_id": search_id})
    return res.deleted_count > 0


# ------------------------------------------------------------------- read

async def get(search_id: str) -> Optional[dict]:
    """One LIVE search, or None (unknown, deleted, or past its day)."""
    if not is_quick_id(search_id):
        return None
    return _clean(await db()[SEARCHES].find_one({"_id": search_id, **_live()}))


async def list_live(limit: int = 200) -> list[dict]:
    cur = db()[SEARCHES].find(_live()).sort("created_at", -1).limit(max(1, limit))
    return [_clean(d) async for d in cur]  # type: ignore[misc]


async def count_live() -> int:
    return await db()[SEARCHES].count_documents(_live())


async def live_ids() -> set[str]:
    return {str(d["_id"]) async for d in db()[SEARCHES].find(_live(), {"_id": 1})}


async def expired() -> list[dict]:
    """Searches whose day is over but which are still on disk -- the
    sweeper's to-do list."""
    cur = db()[SEARCHES].find({"expires_at": {"$lte": _now()}})
    return [_clean(d) async for d in cur]  # type: ignore[misc]


async def counts_for(search_id: str) -> dict[str, int]:
    """How much this search holds: discovered profiles and saved analysis
    readings. Read straight from the quick collections."""
    profiles = await db()[storage_scope.quick_name("profiles")].count_documents(
        {"client_id": search_id})
    analysed = await db()[storage_scope.quick_name("analysis_results")].count_documents(
        {"org_id": search_id, "expires_at": {"$gt": _now()}})
    return {"profiles": profiles, "analysed": analysed}


# ------------------------------------------------------------------ purge

async def purge_data(group_ids: Iterable[str]) -> dict[str, int]:
    """Delete everything filed under these search ids from every quick
    collection. Safe to repeat; returns how many documents went, by
    collection, so the caller can log a real number."""
    ids = sorted({g for g in group_ids if g is not None})
    out: dict[str, int] = {}
    if not ids:
        return out
    # Screenshots are keyed by result id, not by search -- so read the
    # result ids first, then delete both.
    results = db()[storage_scope.quick_name("analysis_results")]
    shots = db()[storage_scope.quick_name("analysis_screenshots")]
    rids = [d["_id"] async for d in results.find({"org_id": {"$in": ids}}, {"_id": 1})]
    if rids:
        res = await shots.delete_many({"_id": {"$in": rids}})
        out["analysis_screenshots"] = res.deleted_count
    for base, key in _DATA_COLLECTIONS:
        res = await db()[storage_scope.quick_name(base)].delete_many({key: {"$in": ids}})
        out[base] = res.deleted_count
    return out


async def orphan_groups() -> set[str]:
    """Every search id that still has quick data but no live search.

    THE ORDER OF THE TWO READS IS THE SAFETY ARGUMENT. Data ids are read
    FIRST and the live searches SECOND. A search is always created before
    anything is written under it, so any id seen in the data was either
    already live when the second read ran (and is kept) or truly gone.
    Reading the live set first would let a search created in between look
    like an orphan and have its first results deleted."""
    seen: set[str] = set()
    for base, key in _DATA_COLLECTIONS:
        values = await db()[storage_scope.quick_name(base)].distinct(key)
        seen.update(str(v) for v in values if v is not None)
    if not seen:
        return set()
    return seen - await live_ids()


async def orphan_screenshots() -> int:
    """Screenshots whose result row is gone. Normally impossible (both go
    together), but a crash between the two deletes would leave one."""
    shots = db()[storage_scope.quick_name("analysis_screenshots")]
    results = db()[storage_scope.quick_name("analysis_results")]
    shot_ids = [d["_id"] async for d in shots.find({}, {"_id": 1})]
    if not shot_ids:
        return 0
    have = {d["_id"] async for d in results.find({"_id": {"$in": shot_ids}}, {"_id": 1})}
    gone = [s for s in shot_ids if s not in have]
    if not gone:
        return 0
    res = await shots.delete_many({"_id": {"$in": gone}})
    return res.deleted_count


# ---------------------------------------------------------------- indexes

async def ensure_indexes() -> None:
    """The quick collections get the SAME indexes as their normal twins --
    the unique ones are what make a re-run update a profile instead of
    duplicating it -- plus the TTL backstops described in the module
    docstring. Best-effort per index, like every other ensure_indexes."""
    from backend.database.repositories import analysis_result_repository as results_db
    from backend.database.repositories import coverage_repository as coverage_db
    from backend.database.repositories import profile_repository as profiles_db

    with storage_scope.use(storage_scope.QUICK):
        for label, fn in (("profiles", profiles_db.ensure_indexes),
                          ("coverage", coverage_db.ensure_indexes),
                          ("analysis results", results_db.ensure_indexes)):
            try:
                await fn()
            except Exception as e:                       # noqa: BLE001
                log.error(f"quick: could not build {label} indexes: {type(e).__name__}: {e}")

    for coll, keys, kwargs in (
        (SEARCHES, [("expires_at", 1)],
         {"name": "ttl_expires_at_grace", "expireAfterSeconds": 3600}),
        (SEARCHES, [("created_at", -1)], {"name": "created_desc"}),
        (storage_scope.quick_name("profiles"), [("first_seen", 1)],
         {"name": "ttl_first_seen", "expireAfterSeconds": RETENTION_HOURS * 3600}),
        (storage_scope.quick_name("discovery_new_window"), [("updated_at", 1)],
         {"name": "ttl_updated_at", "expireAfterSeconds": RETENTION_HOURS * 3600}),
    ):
        try:
            await db()[coll].create_index(keys, **kwargs)
        except Exception as e:                           # noqa: BLE001
            log.error(f"quick: could not build index {kwargs.get('name')!r} on {coll}: "
                      f"{type(e).__name__}: {e}")
