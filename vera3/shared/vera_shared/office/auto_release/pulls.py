"""Какой PR сдан по карточке. Отдельно от cards.py: сдачу принимает mcp, выпуск ведёт бот."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release import ACTION, DEPLOYED, NAME
from vera_shared.office.auto_release.config import Pull, known
from vera_shared.room.release_wait import project_repo
from vera_shared.room.source_kind import SERVICE


def pulls_of(refs: Iterable[Any] | None) -> list[Pull]:
    urls = [ref.get("ref") or ref.get("url") for ref in refs or () if isinstance(ref, dict)]
    return [pull for url in urls if (pull := known(url))]


def submitted_pull(row: Task, data: dict[str, Any]) -> Pull | None:
    """PR из room_task_qa_submit. Чужой проекту карточки PR годится, только если он в ней указан."""
    pull = data["repo"], data["pr"]
    return pull if project_repo(row.project) == pull[0].casefold() or pull in pulls_of(row.refs) else None


async def deployed_pulls(db: AsyncSession, room: str, task_ids: set[str]) -> set[tuple[str, str, int]]:
    """The same merged pull cannot release the same card a second time."""
    if not task_ids:
        return set()
    data = Event.data
    rows = await db.execute(select(Event.task_id, data["repo"].as_string(), data["pr"].as_integer()).where(
        Event.room == room, Event.task_id.in_(task_ids), Event.kind == "metadata_updated",
        Event.agent == NAME, Event.source_kind == SERVICE, data["action"].as_string() == ACTION,
        data["step"].as_string() == DEPLOYED, data["merge"].as_string().is_not(None),
    ))
    return {(task_id, repo, pr) for task_id, repo, pr in rows}
