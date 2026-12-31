"""Bounded read of Vera's current work. No individual job or account requests."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel
from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES
from vera_shared.llm.runtime_activity import STUDIO, runtime_stamp
from vera_shared.outgoing_editor import EMBED

from dashboard.console import studio_broker

log = logging.getLogger(__name__)
TTL_S = 5.0
TIMEOUT_S = 0.9
RECENT = timedelta(minutes=2)
LIMIT = 100


class RuntimeRole(BaseModel):
    id: str
    name: str
    tracked: bool


class RuntimeJob(BaseModel):
    id: str
    agent: str
    role: str
    action: str
    status: Literal["pending", "running", "done", "error", "cancelled"]
    editor: bool
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class RuntimeView(BaseModel):
    available: bool
    complete: bool
    roles: list[RuntimeRole]
    jobs: list[RuntimeJob]


_roles = [RuntimeRole(id=key, name=role[0], tracked=key != "developer")
          for key, role in ROLES.items() if key != "otk"]
_lock = asyncio.Lock()
_cache: tuple[float, RuntimeView] | None = None


def _job(stamp: str, **fields: Any) -> RuntimeJob | None:
    agent = stamp.removesuffix("+editor")
    tool = "studio" if agent in STUDIO else agent
    if tool not in CATALOG or tool == "otk":
        return None
    return RuntimeJob(agent=agent, role=ROLE_BY_TOOL[tool], action=STUDIO.get(agent, CATALOG[tool][0]),
                      editor=tool in EMBED and agent != stamp, **fields)


def _utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _live(item: object, status: str) -> RuntimeJob | None:
    if not isinstance(item, dict) or item.get("status") != status or item.get("completed_at"):
        return None
    ident, stamp = item.get("job_id"), runtime_stamp(item.get("labels"))
    if type(ident) is not int or not 0 < ident < 2**63 or not stamp:
        return None
    try:
        created = _utc(item["created_at"])
        started = _utc(item["started_at"]) if item.get("started_at") else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return _job(stamp, id=f"job:{ident}", status=status, created_at=created, started_at=started)


async def _page(status: str) -> tuple[bool, list[RuntimeJob]] | None:
    # GET jobs lists metadata oldest first. A single unfiltered page hides new jobs.
    try:
        async with asyncio.timeout(TIMEOUT_S):
            page = await studio_broker.request("jobs", **{"label.office_runtime": "vera",
                                                        "status": status, "limit": str(LIMIT)})
        items = page.get("jobs")
        if not isinstance(items, list):
            return None
        jobs = [job for item in items[:LIMIT] if (job := _live(item, status))]
        complete = page.get("pagination_complete") is True and not page.get("next_cursor") and len(items) == len(jobs)
        return complete, jobs
    except Exception as exc:
        # This auxiliary source must not take down the room timeline.
        log.debug("Runtime jobs unavailable (%s)", type(exc).__name__)
        return None


async def _current() -> RuntimeView:
    global _cache
    async with _lock:
        if _cache and time.monotonic() < _cache[0]:
            return _cache[1]
        pages = await asyncio.gather(_page("pending"), _page("running"))
        jobs = {job.id: job for page in pages if page for job in page[1]}
        snapshot = RuntimeView(available=any(pages), complete=all(p and p[0] for p in pages),
                               roles=_roles, jobs=list(jobs.values()))
        _cache = time.monotonic() + TTL_S, snapshot
        return snapshot


async def runtime_activity(receipts: Sequence[Any], now: datetime) -> RuntimeView:
    snapshot = await _current()
    jobs = {job.id: job for job in snapshot.jobs}
    for _, at, _, success, key, stamp in receipts:
        if not (isinstance(stamp, str) and isinstance(key, str) and re.fullmatch(r"job:[1-9]\d{0,18}", key)):
            continue
        completed = at.replace(tzinfo=UTC)
        if now - RECENT <= completed <= now:
            job = _job(stamp, id=key, status="done" if success else "error", completed_at=completed)
            if job:
                jobs[key] = job
    return snapshot.model_copy(update={"jobs": list(jobs.values())})
