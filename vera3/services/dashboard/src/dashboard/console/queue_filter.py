"""Фильтр очереди по проекту и области как условие SQL."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, func, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.routing.project_key import project_key_or_none

from dashboard import tasks_repo
from dashboard.console.areas import Area, AreaRules, area_of


def canonical_project(name: str | None) -> str | None:
    """Office project key: muai and vera are one project, as in office.common_pool."""
    return inbox_project_key(name) or project_key_or_none(name)


async def _project(s: AsyncSession, project: str, ignore_case: bool) -> ColumnElement[bool]:
    if not ignore_case:
        return func.coalesce(RoomTaskRow.project, "") == project
    key = canonical_project(project)
    if key is None:
        return true()
    return RoomTaskRow.project.in_([n for n in await tasks_repo.project_names(s) if canonical_project(n) == key])


async def queue_filter(s: AsyncSession, since: datetime, rules: AreaRules, *, area: Area | None,
                       project: str | None, ignore_project_case: bool) -> ColumnElement[bool]:
    chosen = true() if project is None else await _project(s, project, ignore_project_case)
    if area is None:
        return chosen
    # Область видна и по ссылкам с путями, их разбирает только area_of. Тексты карточек для этого не читаются.
    rows = await tasks_repo.area_fields(s, since, predicate=chosen)
    return tuple_(RoomTaskRow.room, RoomTaskRow.task_id).in_(
        [(row.room, row.task_id) for row in rows if area_of(row, rules) == area])
