"""Shared cache for the watchdog worker and dashboard. Never extends a task lease."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from vera_shared.db.engine import Base, get_session
from vera_shared.db.models import JsonType
from vera_shared.db.models_room import RoomTaskRow as Task

from dashboard.console.task_links import Link, bindings

Pair = tuple[str, int]


class Snapshot(Base):
    __tablename__ = "office_github_snapshot"
    repo: Mapped[str] = mapped_column(String(64), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempted: Mapped[datetime] = mapped_column(DateTime)
    checked: Mapped[datetime | None] = mapped_column(DateTime)
    facts: Mapped[dict | None] = mapped_column(JsonType)


async def snapshots(db: AsyncSession, links: list[Link]) -> dict[Pair, Snapshot]:
    pairs = {(link.repo, link.number) for link in links}
    if not pairs:
        return {}
    query = select(Snapshot).where(tuple_(Snapshot.repo, Snapshot.number).in_(pairs))
    return {(row.repo, row.number): row for row in await db.scalars(query)}


async def pending(before: datetime) -> list[Pair]:
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(Task.status.not_in(("done", "cancelled")))))
        links = [link for group in (await bindings(db, rows)).values() for link in group]
        known = await snapshots(db, links)
        pairs = {(link.repo, link.number) for link in links}

    def attempted(pair: Pair) -> datetime:
        return known[pair].attempted if pair in known else datetime.min

    return sorted((p for p in pairs if attempted(p) <= before), key=lambda p: (attempted(p), p))


async def save(pair: Pair, now: datetime, facts: dict | None) -> None:
    async with get_session() as db:
        row = await db.get(Snapshot, pair, with_for_update=True)
        if not row:
            row = Snapshot(repo=pair[0], number=pair[1])
            db.add(row)
        elif row.attempted >= now:
            return
        row.attempted = now
        if facts:
            row.checked, row.facts = now, facts
        await db.commit()
