"""Какой PR сдан по карточке. Отдельно от cards.py: сдачу принимает mcp, выпуск ведёт бот."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release.config import Pull, known
from vera_shared.room.release_wait import project_repo


def pulls_of(refs: Iterable[Any] | None) -> list[Pull]:
    urls = [ref.get("ref") or ref.get("url") for ref in refs or () if isinstance(ref, dict)]
    return [pull for url in urls if (pull := known(url))]


def submitted_pull(row: Task, data: dict[str, Any]) -> Pull | None:
    """PR из room_task_qa_submit. Чужой проекту карточки PR годится, только если он в ней указан."""
    pull = data["repo"], data["pr"]
    return pull if project_repo(row.project) == pull[0].casefold() or pull in pulls_of(row.refs) else None
