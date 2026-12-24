"""Происхождение событий для проверки доступа. Читается из `events` и Входящих каждый раз, а не хранится в очереди.

Отметку «личное» могут поставить позже, чем событие попало в очередь, поэтому копия устарела бы.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.knowledge.accounts import SourceAccounts
from vera_shared.knowledge.events_view import WITHDRAWN_STATUSES
from vera_shared.knowledge.scope import Origin, Reader, all_allowed
from vera_shared.room.personal import private_project


def personal_mark(project: str | None, mark: bool | None) -> bool | None:
    """Личный или семейный проект и отметка Входящих закрывают. Рабочим событие делает только явное снятие."""
    if mark or private_project(project):
        return True
    return mark


async def readable_rows(s: AsyncSession, row_ids: Iterable[int], reader: Reader,
                        accounts: SourceAccounts) -> set[int]:
    """Какие строки events этот читатель видит сейчас. Скрытых и удалённых в ответе нет."""
    e, item = EventRow, InboxItemRow
    rows = (await s.execute(select(e.id, e.source, e.account, e.project, item.personal).outerjoin(
        item, and_(item.source_kind == "event", item.source_ref == cast(e.id, String))).where(
        e.id.in_(list(row_ids)), e.triage_status.not_in(sorted(WITHDRAWN_STATUSES))))).all()
    registry = accounts.registry((source, account or "") for _, source, account, _, _ in rows)
    return {row_id for row_id, source, account, project, mark in rows if all_allowed(
        [Origin(source, account, personal_mark(project, mark))], reader, registry)}
