"""Same evidence for the list, changes and detail. No HTTP on the response path."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.room.task_attention import _fresh
from vera_shared.room.task_number import task_numbers
from vera_shared.timeutil import utc_naive_now

from dashboard.console.contracts import QueueItem
from dashboard.console.revision_repo import Snapshot, snapshots
from dashboard.console.task_links import Link, bindings
from dashboard.tasks_service import TaskItem


def evidence(link: Link, row: Snapshot | None, *, now: datetime | None = None) -> dict:
    base = {"repo": link.repo, "pr": link.number, "qa": link.check, "expected": link.expected}
    if not row or not row.checked or not row.facts:
        return {**base, "sync": "error" if row else "pending"}
    stale = not _fresh(row, now or utc_naive_now())
    changed = bool(link.expected and not row.facts["sha"].startswith(link.expected))
    return {**base, **row.facts, "checked": row.checked.isoformat() + "Z", "changed": changed,
            "sync": "stale" if stale else "fresh", "ambiguous": link.inferred and changed}


async def enrich(items: list[QueueItem], raws: list[TaskItem]) -> None:
    groups = {(raw.row.room, raw.row.task_id): raw.revision_links for raw in raws if raw.revision_links}
    unread = [raw.row for raw in raws if raw.revision_links is None]
    if not items:
        return
    async with get_session() as db:
        numbers = await task_numbers(db, [(item.room, item.task_id) for item in items])
        for item in items:
            item.task_number = numbers.get((item.room, item.task_id))
        if not groups and not unread:
            return
        # The area is an owner filter. Access is governed by is_personal inside bindings.
        groups.update(await bindings(db, unread))
        known = await snapshots(db, [link for group in groups.values() for link in group])
        now = utc_naive_now()
        for item in items:
            links = groups.get((item.room, item.task_id), [])
            if links:
                item.revisions = [evidence(link, known.get((link.repo, link.number)), now=now) for link in links]
