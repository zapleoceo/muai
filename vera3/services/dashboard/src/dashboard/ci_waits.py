"""Ask GitHub about the checks that cards wait for. One check per turn: the hourly limit is shared.

Only the CI workflow of the project counts (`qa_source`): other workflows have checks with the same names."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.pm_recovery import ready_for_event
from vera_shared.room import qa_source
from vera_shared.room.ci_wait import CiCheck, CiVerdict
from vera_shared.room.task_attention import attention_map
from vera_shared.room.wait_link import awaited_checks

from dashboard.console import office_qa_github as github

log = logging.getLogger(__name__)
CHECK_EVERY = timedelta(minutes=5)  # a turn costs one request, the last one three
_KEEP = timedelta(days=7)
_asked: dict[CiCheck, datetime] = {}


async def _awaited(room: str, now: datetime) -> dict[CiCheck, list[str]]:
    """Cards that only their check holds back: a paused one must not spend requests."""
    found: dict[CiCheck, list[str]] = {}
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(
            Task.room == room, Task.status.in_(("open", "in_progress")), Task.waiting_until > now,
            or_(Task.lease_until.is_(None), Task.lease_until <= now)).order_by(Task.task_id)))
        checks = await awaited_checks(db, rows)
        rows = [row for row in rows if row.task_id in checks]
        labels = await attention_map(db, rows, now)
        for row in rows:
            check = checks[row.task_id]
            if await ready_for_event(db, row, labels[room, row.task_id], now):
                found.setdefault(check, []).append(row.task_id)
    return found


async def _result(on: CiCheck) -> CiVerdict | None:
    """A run in progress says nothing yet: after a restart its checks still show the previous attempt."""
    run = qa_source.latest_run({"repo": on.repo, "sha": on.head_sha}, await github.runs_of(on.repo, on.head_sha))
    if run is None or run["status"] != "completed":
        return None
    found = [job["conclusion"] for job in await github.jobs_of(on.repo, run) if job["name"] == on.check]
    conclusion = next((c for c in found if c != "success"), "success") if found else None
    # read after the result: a commit pushed meanwhile makes that result an old one
    if (await github.pull(on.repo, on.pr))["head"]["sha"] != on.head_sha:
        return CiVerdict(on, "stale", conclusion)
    if not found:
        return CiVerdict(on, "absent", None)
    return CiVerdict(on, "green" if conclusion == "success" else "failed", conclusion)


async def verdict(awaited: CiCheck) -> CiVerdict | None:
    """None while the run goes on, is absent or GitHub does not answer. The pause after its limit is shared with QA."""
    try:
        return await _result(awaited)
    except (github.Later, github.Missing, KeyError, TypeError, ValueError) as exc:
        log.warning("CI wait stays until its time: %s %s", type(exc).__name__, exc)
        return None


async def next_verdict(room: str, now: datetime) -> tuple[CiVerdict | None, list[str]]:
    """The result of the check asked about longest ago, with the cards that wait for it."""
    if _asked and now - max(_asked.values()) < CHECK_EVERY:
        return None, []
    if not (awaited := await _awaited(room, now)):
        return None, []
    for old in [check for check, at in _asked.items() if now - at > _KEEP]:
        del _asked[old]
    check = min(awaited, key=lambda c: (_asked.get(c, datetime.min), c))
    _asked[check] = now
    return await verdict(check), awaited[check]
