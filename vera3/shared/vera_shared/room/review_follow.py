"""The server keeps its own review going: a newer SHA, another model, a wait for the quota. None of it needs a person."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.room import qa_batch, qa_probe
from vera_shared.room.qa import SHA, _current, _server, _session, _write
from vera_shared.room.qa_independence import LEASE
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

_VERSION = ("repo", "pr", "sha", "developer", "developer_instance", "project")


@qa_probe.outside_lock
async def again(room: str, task_id: str, revision: int, reason: str, *, sha: str | None = None,
                session: AsyncSession | None = None) -> int:
    """Put the submission back to the start of the queue, with the last SHA of the PR when it has moved.

    The authors stay those of the submission: the service only follows the pull request."""
    if sha is not None and not SHA.fullmatch(sha):
        raise ValueError("Нужен полный SHA")
    async with _session(session) as db:
        # A checkout fallback is a technical stop of the server itself, so the server may lift it.
        row, old = await _server(db, room, task_id, revision, recovered=("again", sha))
        if result := await qa_batch.check(db, row, old):
            return result["revision"]
        data = {key: old.data.get(key) for key in _VERSION} | ({"sha": sha} if sha else {})
        if "package" in old.data:
            if sha and sha != old.data["sha"]:
                raise TaskBusy(qa_batch.DEFER)
            data["package"] = old.data["package"]
            data["package_fence"] = old.data["package_fence"]
        elif old.data.get("single_pr"):
            data["single_pr"] = True
        row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
        event = await _write(db, row, "qa_submitted", data,
                             f"ОТК {data['repo']} #{data['pr']} {data['sha']}. {reason}",
                             to=row.lease_holder if sha else None)
        return event.id


async def hand_over(room: str, task_id: str, revision: int, run: str, reason: str, *,
                    session: AsyncSession | None = None) -> int:
    """The same review goes on in another engine event."""
    async with _session(session) as db:
        row, old = await _current(db, room, task_id, revision, ("qa_running",))
        row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
        event = await _write(db, row, "qa_running", {**old.data, "run": run}, reason)
        return event.id


async def hold(room: str, task_id: str, revision: int) -> None:
    """Keep the lease while the reviewer waits for its quota: an expired one would drop the review."""
    async with _session(None) as db:
        row, _ = await _current(db, room, task_id, revision, ("qa_running",))
        row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
