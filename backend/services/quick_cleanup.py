"""Deletes quick searches -- and everything in them -- when their day is up.

Also the one place that deletes a quick search on request (`remove`), so
the analyst's Delete button and the 24-hour expiry do exactly the same
thing in the same order:

  1. STOP ITS JOBS. A sweep or an analysis still running would otherwise
     keep writing rows for a search that no longer exists.
  2. DELETE ITS DATA from every quick collection.
  3. DELETE THE SEARCH ITSELF.

A job told to stop can still land a row or two in the seconds it takes to
notice. Those are caught by the orphan pass on the next sweep, which
deletes any quick data whose search is gone -- so nothing a stopped job
writes late can survive.

Every step logs what it actually removed. A cleanup that silently did
nothing would look exactly like one that worked.
"""

from __future__ import annotations

import asyncio
from typing import Optional

from backend.database.repositories import quick_repository as quick_db
from backend.shared.logging import get_logger

log = get_logger("quick.cleanup")

# How often the sweeper looks. A search is invisible to the UI the moment
# it expires (every read filters on `expires_at`); this only decides how
# soon its data is physically gone, so a couple of minutes is plenty.
SWEEP_INTERVAL_S = 120

_task: Optional[asyncio.Task] = None


async def _stop_jobs(search: dict) -> int:
    """Cancel every job filed under this search. Never raises: a job that
    is already finished, evicted or unknown is simply not running."""
    from backend.analysis.runner import analysis_runner
    from backend.discovery.runner import discovery_runner

    stopped = 0
    for job_id in search.get("discovery_job_ids") or []:
        try:
            if await discovery_runner.cancel(job_id):
                stopped += 1
        except Exception as e:                           # noqa: BLE001
            log.warning(f"quick {search.get('id')}: could not stop sweep {job_id}: "
                        f"{type(e).__name__}: {e}")
    for job_id in search.get("analysis_job_ids") or []:
        try:
            if await analysis_runner.cancel(job_id):
                stopped += 1
        except Exception as e:                           # noqa: BLE001
            log.warning(f"quick {search.get('id')}: could not stop analysis {job_id}: "
                        f"{type(e).__name__}: {e}")
    return stopped


async def remove(search: dict, *, why: str) -> dict[str, int]:
    """Stop, purge and delete one quick search. Returns what was removed."""
    sid = search["id"]
    stopped = await _stop_jobs(search)
    removed = await quick_db.purge_data([sid])
    await quick_db.delete(sid)
    log.info(f"quick search {sid} ({search.get('name') or 'unnamed'}) deleted ({why}): "
             f"stopped {stopped} job(s), removed {removed}")
    return {"jobs_stopped": stopped, **removed}


async def sweep_once() -> dict[str, int]:
    """One pass: every expired search, then every orphan. Returns totals."""
    totals = {"expired": 0, "orphans": 0, "documents": 0}
    for search in await quick_db.expired():
        try:
            removed = await remove(search, why="24 hours are up")
            totals["expired"] += 1
            totals["documents"] += sum(v for k, v in removed.items() if k != "jobs_stopped")
        except Exception as e:                           # noqa: BLE001 - next pass retries
            log.error(f"quick search {search.get('id')}: expiry cleanup failed, will retry: "
                      f"{type(e).__name__}: {e}")
    orphans = await quick_db.orphan_groups()
    if orphans:
        removed = await quick_db.purge_data(orphans)
        totals["orphans"] = len(orphans)
        totals["documents"] += sum(removed.values())
        log.info(f"quick cleanup: removed leftover data of {len(orphans)} deleted/expired "
                 f"search(es): {removed}")
    totals["documents"] += await quick_db.orphan_screenshots()
    return totals


async def _loop() -> None:
    while True:
        try:
            await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:                           # noqa: BLE001 - keep sweeping
            log.error(f"quick cleanup pass failed, retrying in {SWEEP_INTERVAL_S}s: "
                      f"{type(e).__name__}: {e}")
        await asyncio.sleep(SWEEP_INTERVAL_S)


def start_monitor() -> None:
    """Idempotent, like every other monitor started at storage bring-up."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop())


def stop_monitor() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
