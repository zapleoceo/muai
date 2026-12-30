"""Отпечатки того, из чего собрана очередь «На разбор». Только чтение, без текста писем."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import String, cast, func, literal_column, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

from dashboard.console.finance import letter_query


async def documents_mark(kinds: Iterable[str]) -> str:
    """Документы Финансов не всегда несут номер правки. Любую правку строки в Postgres выдаёт xmin, в SQLite (тесты) — содержание."""
    async with get_session() as s:
        postgres = s.bind.dialect.name == "postgresql"
        edits = (
            cast(literal_column("console_studio_items.xmin"), String)
            if postgres
            else cast(Item.body, String)
        )
        found = (
            await s.execute(
                select(Item.kind, Item.id, edits)
                .where(Item.kind.in_(sorted(kinds)))
                .order_by(Item.kind, Item.id)
            )
        ).all()
    return hashlib.sha256(repr([tuple(row) for row in found]).encode()).hexdigest()


async def letters_mark(left: datetime, right: datetime) -> tuple[str, ...]:
    """Число и последний ID подходящих писем за период; правки проверяет срок жизни очереди."""
    async with get_session() as s:
        stmt = (
            select(func.count(), func.max(E.id))
            .select_from(E)
            .where(
                E.triage_status == "done",
                *letter_query._candidate_permitted(),
                E.occurred_at >= left,
                E.occurred_at < right,
                letter_query.with_money(),
            )
        )
        return tuple(str(value) for value in (await s.execute(stmt)).one())
