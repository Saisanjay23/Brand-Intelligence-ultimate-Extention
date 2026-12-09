"""Workspace checks for routes shared by client and Quick requests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.database import storage_scope
from backend.database.repositories import quick_repository as quick_db
from backend.shared.errors import NotFoundError, StorageUnavailableError

if TYPE_CHECKING:
    from backend.analysis.runner import AnalysisJob
    from backend.discovery.runner import DiscoveryJob


async def require_search(search_id: str) -> dict:
    try:
        search = await quick_db.get(search_id.strip())
    except Exception as e:
        raise StorageUnavailableError(
            f"Quick searches could not be read ({type(e).__name__}) -- try again") from e
    if search is None:
        raise NotFoundError(
            "This quick search no longer exists -- it was deleted, or its "
            f"{quick_db.RETENTION_HOURS} hours are up.")
    return search


async def quick_keywords(group_id: str) -> dict | None:
    """Return the live Quick workspace's keywords in discovery's field names."""
    if not storage_scope.is_quick():
        return None
    search = await require_search(group_id)
    return {"name_keywords": search.get("individual_keywords") or [],
            "domain_keywords": search.get("domain_keywords") or []}


async def require_job_scope(job_id: str, job: AnalysisJob | DiscoveryJob | None) -> None:
    # An absent job can only have a durable receipt on the client side.
    search_id = job.quick_search_id if job is not None else ""
    if bool(search_id) != storage_scope.is_quick():
        raise NotFoundError(f"No job {job_id!r} in this workspace.")
    if search_id:
        await require_search(search_id)
