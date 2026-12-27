"""Cached GitHub evidence shared by the dashboard and Room."""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType

Pair = tuple[str, int]


class Snapshot(Base):
    __tablename__ = "office_github_snapshot"
    repo: Mapped[str] = mapped_column(String(64), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempted: Mapped[datetime] = mapped_column(DateTime)
    checked: Mapped[datetime | None] = mapped_column(DateTime)
    facts: Mapped[dict | None] = mapped_column(JsonType)


async def read_snapshots(db: AsyncSession, pairs: Collection[Pair]) -> dict[Pair, Snapshot]:
    if not pairs:
        return {}
    query = select(Snapshot).where(tuple_(Snapshot.repo, Snapshot.number).in_(pairs))
    return {(row.repo, row.number): row for row in await db.scalars(query)}
