"""Durable receipts for keyed Discover actions, including the most recent poll state.

The request identity is MongoDB's primary key. Each server process has an owner
ID so a replacement can take over the original plan and reject late writes
from a previous process. Per-search receipts survive progress snapshot delays.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from bson import BSON
from pymongo import ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError
from pymongo.write_concern import WriteConcern

from backend.database.connection import db


COLLECTION = "discovery_jobs"
ACTIVE = ("starting", "queued", "running", "resuming")
_ADMITTED = ("queued", "running", "resuming")
_MAJORITY = WriteConcern(w="majority")


def _collection():
    return db().get_collection(COLLECTION, write_concern=_MAJORITY)


async def reserve(group_id: str, request_id: str, fingerprint: bytes, proposed_job_id: str,
                  options: dict, owner: str) -> tuple[dict, bool]:
    """Return the winning receipt and whether this caller inserted it.

    Only requested keywords from the validated options are needed to display
    the job while the runner is loading its full search plan.
    """
    key = {"group_id": group_id, "request_id": request_id}
    now = datetime.now(timezone.utc)
    state = {
        "job_id": proposed_job_id, "group_id": group_id, "status": "queued",
        "keywords": [*options.get("individual_keywords", []), *options.get("domain_keywords", [])],
        "message": "Preparing discovery job.", "total": 0, "completed": 0,
        "found": 0, "new": 0, "platforms": [],
    }
    fields = {
        **key, "job_id": proposed_job_id, "fingerprint": fingerprint,
        "owner": owner, "status": "starting", "state": state,
        "accepted": None, "created_at": now, "updated_at": now,
    }
    coll = _collection()
    try:
        previous = await coll.find_one_and_update(
            {"_id": key}, {"$setOnInsert": fields}, upsert=True,
            return_document=ReturnDocument.BEFORE,
        )
    except DuplicateKeyError:
        # A concurrent upsert can win on this request. A collision on the
        # separate job-id index is a real error and must not admit a second job.
        previous = await coll.find_one({"_id": key})
        if previous is None:
            raise
    if previous is not None:
        return previous, False
    return {"_id": key, **fields}, True


async def get(job_id: str) -> dict | None:
    return await _collection().find_one({"job_id": job_id})


def _cells():
    return db().get_collection("discovery_job_cells", write_concern=_MAJORITY)


def _plans():
    return db().get_collection("discovery_job_plans", write_concern=_MAJORITY)


def _cell_key(platform: str, kw_type: str, search: str, tab: str) -> str:
    identity = json.dumps([platform, kw_type, search.strip().lower(), tab], ensure_ascii=False)
    return hashlib.sha256(identity.encode()).hexdigest()


def _planned_cells(manifest: dict):
    scope = manifest["scope"]
    for platform, tabs in manifest["tabs"].items():
        if scope is None:
            for item in manifest["keyword_plan"]:
                for tab in tabs:
                    yield platform, item["kw_type"], item["search"], tab
        else:
            for item in scope[platform]:
                yield platform, item["kw_type"], item["search"], item["tab"]


async def _prepare_manifest(job_id: str, owner: str, manifest: dict):
    # Declare cells before dispatch. A superseded owner cannot insert a late result.
    raw = BSON.encode(manifest)
    origin = hashlib.sha256(job_id.encode() + owner.encode()).hexdigest()
    batch = []
    for identity in _planned_cells(manifest):
        key = _cell_key(*identity)
        batch.append(UpdateOne({"_id": origin + key},
                               {"$setOnInsert": {"origin": origin, "job_id": job_id, "cell": key,
                                                 "owner": owner, "fence": 0}}, upsert=True))
        if len(batch) == 500:
            await _cells().bulk_write(batch, ordered=False)
            batch = []
    if batch:
        await _cells().bulk_write(batch, ordered=False)
    # Keep large keyword expansions out of the document used by polling.
    chunk = 1024 * 1024
    if len(raw) <= chunk:
        return origin, manifest
    for n, offset in enumerate(range(0, len(raw), chunk)):
        page = {"data": raw[offset:offset + chunk], "job_id": job_id, "owner": owner}
        await _plans().update_one({"_id": f"{origin}/{n}"}, {"$set": page}, upsert=True)
    return origin, {"version": manifest["version"], "pages": (len(raw) + chunk - 1) // chunk}


async def publish(job_id: str, owner: str, state: dict, accepted: dict | None = None,
                  *, manifest: dict | None = None) -> bool:
    """Publish a poll snapshot. A superseded owner cannot change it or reopen a terminal job."""
    fields = {"state": state, "status": state["status"], "updated_at": datetime.now(timezone.utc)}
    if accepted is not None:
        fields["accepted"] = accepted
    if manifest is not None:
        if accepted is None:
            raise ValueError("A frozen discovery plan must accompany its admission.")
        # Freeze the exact plan in the same write that authorizes dispatch.
        # Later progress writes can never overwrite it or clear completed cells.
        origin, stored = await _prepare_manifest(job_id, owner, manifest)
        fields.update(manifest=stored, origin=origin, fence=0)
        result = await _collection().update_one(
            {"job_id": job_id, "owner": owner, "status": "starting", "manifest": {"$exists": False}},
            {"$set": fields},
        )
        return bool(result.matched_count)
    writable = [{"status": {"$in": ACTIVE}}]
    if state["status"] in {"done", "failed", "cancelled"} and not state.get("avatars_settling"):
        # Completed searches can still have image writes in flight. Only that
        # final transition may update an already-terminal snapshot.
        writable.append({"status": state["status"], "state.avatars_settling": True})
    result = await _collection().update_one({"job_id": job_id, "owner": owner, "$or": writable},
                                            {"$set": fields})
    return bool(result.matched_count)


async def record_cell(job_id: str, owner: str, platform: str, kw_type: str, search: str,
                      tab: str, result: dict) -> bool:
    """Commit a settled search once, independently of throttled progress snapshots."""
    query = {"job_id": job_id, "owner": owner, "cell": _cell_key(platform, kw_type, search, tab)}
    receipt = {**result, "platform": platform, "kw_type": kw_type, "search": search, "tab": tab}
    coll = _cells()
    saved = await coll.update_one({**query, "result": {"$exists": False}},
                                  {"$set": {"result": receipt}, "$currentDate": {"settled_at": True}})
    if saved.matched_count:
        return True
    # A retry after losing the acknowledgement of a committed write succeeds.
    return await coll.find_one({**query, "result": {"$exists": True}}, {"_id": 1}) is not None


async def pause_for_resume(job_id: str, old_owner: str, state: dict) -> bool:
    """Close the previous writer before a matching request can claim the job."""
    coll = _collection()
    job = await coll.find_one_and_update(
        {"job_id": job_id, "owner": old_owner, "status": {"$in": _ADMITTED}, "manifest": {"$exists": True},
         "state.cancel_requested": {"$ne": True}},
        {"$set": {"status": "pausing", "state": state, "updated_at": datetime.now(timezone.utc)},
         "$inc": {"fence": 1}}, return_document=ReturnDocument.AFTER,
    )
    if job is None:
        job = await coll.find_one({"job_id": job_id, "owner": old_owner, "status": "pausing"})
    if job is None:
        return False
    # The two phases are restartable. An older phase can never overwrite a
    # higher fencing epoch, even on a standalone database without transactions.
    await _cells().update_many({"origin": job["origin"], "fence": {"$lt": job["fence"]}},
                               {"$set": {"owner": None, "fence": job["fence"]}})
    # The progress snapshot may lag the last several committed searches. A
    # poll or a Stop while paused must describe the same work as resumption.
    state = job["state"]
    committed = {"origin": job["origin"], "result": {"$exists": True}}
    counts = {r["_id"]: r async for r in _cells().aggregate([
        {"$match": committed}, {"$group": {"_id": "$result.platform", "completed": {"$sum": 1},
         "found": {"$sum": "$result.hits_found"}, "new": {"$sum": "$result.hits_new"}}}
    ])}
    for platform in state.get("platforms", []):
        tally = counts.get(platform["platform"], {})
        platform.update(keywords_done=tally.get("completed", 0), found=tally.get("found", 0), new=tally.get("new", 0))
    for key in ("completed", "found", "new"):
        state[key] = sum(row[key] for row in counts.values())
    tail = _cells().find(committed, {"result": 1}).sort([("settled_at", -1), ("_id", -1)]).limit(30)
    state["history"] = list(reversed([r["result"] async for r in tail]))
    result = await coll.update_one({"job_id": job_id, "owner": old_owner, "status": "pausing"},
                                   {"$set": {"status": "paused", "state": state}})
    return bool(result.matched_count)


async def pause_start(job_id: str, old_owner: str, state: dict) -> bool:
    result = await _collection().update_one({"job_id": job_id, "owner": old_owner, "status": "starting"},
                                            {"$set": {"status": "paused_start", "state": state}})
    if result.matched_count:
        await _discard_preparation(job_id, old_owner)
    return bool(result.matched_count)


async def claim_resume(job_id: str, old_owner: str, new_owner: str) -> dict | None:
    return await _collection().find_one_and_update(
        {"job_id": job_id, "owner": old_owner, "status": "paused", "state.cancel_requested": {"$ne": True}},
        {"$set": {"owner": new_owner, "status": "resuming", "state.status": "queued",
                  "state.message": "Preparing to resume the remaining searches.",
                  "state.resume_required": True, "updated_at": datetime.now(timezone.utc)}, "$inc": {"fence": 1}},
        return_document=ReturnDocument.AFTER,
    )


async def load_resume(job_id: str, owner: str, *, status: str = "resuming") -> dict | None:
    job = await _collection().find_one({"job_id": job_id, "owner": owner, "status": status,
                                        "manifest": {"$exists": True}})
    if job is None:
        return None
    origin = job["origin"]
    await _cells().update_many({"origin": origin, "fence": {"$lt": job["fence"]}},
                               {"$set": {"owner": owner, "fence": job["fence"]}})
    if pages := job["manifest"].get("pages"):
        raw = bytearray()
        for n in range(pages):
            page = await _plans().find_one({"_id": f"{origin}/{n}"})
            if page is None:
                raise ValueError("Incomplete stored discovery plan")
            raw.extend(page["data"])
        job["manifest"] = BSON(bytes(raw)).decode()
    results = _cells().find({"origin": origin, "owner": owner, "result": {"$exists": True}},
                            {"cell": 1, "result": 1}).sort([("settled_at", 1), ("_id", 1)])
    job["completed_cells"] = {row["cell"]: row["result"] async for row in results}
    return job


async def claim_start(job_id: str, old_owner: str, new_owner: str) -> dict | None:
    return await _collection().find_one_and_update(
        {"job_id": job_id, "owner": old_owner, "status": "paused_start", "accepted": None},
        {"$set": {"owner": new_owner, "status": "starting", "recovering_start": True, "state.resume_required": True,
                  "updated_at": datetime.now(timezone.utc)}}, return_document=ReturnDocument.AFTER,
    )


async def _discard_preparation(job_id: str, owner: str) -> None:
    await _cells().delete_many({"job_id": job_id, "owner": owner, "fence": 0})
    await _plans().delete_many({"job_id": job_id, "owner": owner})


async def cancel_paused(job_id: str) -> bool:
    """Cancel a waiting job unless a worker has already claimed it to resume."""
    now = datetime.now(timezone.utc)
    message = "Cancelled while waiting to resume."
    result = await _collection().update_one(
        {"job_id": job_id, "status": {"$in": ["paused", "paused_start"]}},
        {"$set": {"status": "cancelled", "state.status": "cancelled", "state.message": message,
                  "state.cancel_requested": True, "state.resume_required": False, "state.finished_at": now.isoformat(),
                  "state.finished_at_ts": now.timestamp(), "state.estimated_remaining_seconds": None,
                  "state.avatars_settling": False, "updated_at": now}},
    )
    return bool(result.matched_count)


async def interrupt(job_id: str, expected_owner: str, state: dict) -> bool:
    """Close an abandoned receipt in one write. Terminal records reject all subsequent writes."""
    if state["status"] not in {"failed", "cancelled"}:
        raise ValueError("An interrupted discovery job must be failed or cancelled.")
    return await publish(job_id, expected_owner, state)


async def release_failed_start(job_id: str, owner: str) -> bool:
    """Release a reservation only when its owner never admitted the scan."""
    result = await _collection().delete_one({"job_id": job_id, "owner": owner, "status": "starting"})
    if result.deleted_count:
        await _discard_preparation(job_id, owner)
    return bool(result.deleted_count)


async def recovery_candidates(owner: str) -> AsyncIterator[dict]:
    """Yield prior incarnations' unfinished jobs in bounded read batches."""
    cursor = _collection().find({"owner": {"$ne": owner},
                                 "$or": [{"status": {"$in": (*ACTIVE, "pausing")}}, {"state.avatars_settling": True}]})
    async for doc in cursor.sort([("created_at", 1), ("job_id", 1)]).batch_size(32):
        yield doc


async def ensure_indexes() -> None:
    coll = _collection()
    await coll.create_index("job_id", unique=True)
    await coll.create_index([("status", 1), ("created_at", 1), ("job_id", 1)])
    await _cells().create_index([("job_id", 1), ("owner", 1), ("cell", 1)])
    await _cells().create_index("origin")
