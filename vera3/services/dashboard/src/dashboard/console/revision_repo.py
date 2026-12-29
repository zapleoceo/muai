"""Shared cache for the watchdog worker and dashboard. Never extends a task lease."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.revision_snapshot import Pair, Snapshot, read_snapshots
from vera_shared.room.task_events import record_event

from dashboard.console.task_links import Key, Link, bindings


def _state(facts: dict | None) -> tuple:
    facts = facts or {}
    fields = ("sha", "state", "ci", "ci_run", "review", "release", "deploy_run", "tip", "merge_sha", "revert_sha")
    activity = [facts.get(key) or {} for key in ("ci_activity", "deploy_activity")]
    return tuple(facts.get(key) for key in fields) + tuple(
        (run.get("status"), run.get("conclusion")) for run in activity)


async def _signal(db: AsyncSession, pair: Pair, now: datetime, candidates: frozenset[Key]) -> None:
    query = select(Task).where(Task.status.not_in(("done", "cancelled")),
                               tuple_(Task.room, Task.task_id).in_(candidates))
    rows = list(await db.scalars(query))
    for (room, task_id), links in (await bindings(db, rows)).items():
        if any((link.repo, link.number) == pair for link in links):
            await record_event(db, room=room, task_id=task_id, kind="metadata_updated", agent="office_dashboard",
                               source_kind="service", at=now, data={"action": "git_revision_changed",
                                                                  "repo": pair[0], "pr": pair[1]})


async def snapshots(db: AsyncSession, links: list[Link]) -> dict[Pair, Snapshot]:
    return await read_snapshots(db, {(link.repo, link.number) for link in links})


async def pending(before: datetime) -> list[tuple[Pair, frozenset[Key]]]:
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(Task.status.not_in(("done", "cancelled")))))
        targets: dict[Pair, set[Key]] = {}
        for key, group in (await bindings(db, rows)).items():
            for link in group:
                targets.setdefault((link.repo, link.number), set()).add(key)
        known = await read_snapshots(db, targets.keys())

    def attempted(pair: Pair) -> datetime:
        return known[pair].attempted if pair in known else datetime.min

    due = sorted((p for p in targets if attempted(p) <= before), key=lambda p: (attempted(p), p))
    return [(p, frozenset(targets[p])) for p in due]


async def save(pair: Pair, now: datetime, facts: dict | None, candidates: frozenset[Key]) -> None:
    async with get_session() as db:
        row = await db.get(Snapshot, pair, with_for_update=True)
        if not row:
            row = Snapshot(repo=pair[0], number=pair[1])
            db.add(row)
        elif row.attempted >= now:
            return
        last_success = bool(row.checked and row.attempted == row.checked)
        expired = bool(row.checked and now - row.checked > timedelta(minutes=15))
        previous = row.facts or {}
        if (facts and previous.get("release") == "deployed" and previous.get("sha") == facts.get("sha")
                and facts.get("state") == "merged" and facts.get("release") in ("merged", "running", "failed")):
            # A later master rollout does not undo this PR's verified deployment.
            # Keep the status shown on the board, but not a fresh deployment receipt.
            fields = ("release", "deploy_run", "tip", "deploy_activity")
            facts = {**facts, **{key: previous[key] for key in fields if key in previous}}
        if facts:
            changed = not last_success or expired or _state(facts) != _state(previous)
        else:
            # A first failure changes pending to error, a later one can invalidate a success.
            changed = row.attempted is None or last_success
        row.attempted = now
        if facts:
            row.checked, row.facts = now, facts
        if changed:
            await _signal(db, pair, now, candidates)
        await db.commit()
