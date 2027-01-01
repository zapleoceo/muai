"""Что увидит владелец: итог пишет исполнитель, выпуск только переносит его."""
from __future__ import annotations

import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release.config import Pull, known
from vera_shared.room.office_report import owner_result_text

RETURN = "Возврат на доработку:"
ASKED = "Карточка ждёт ответа на открытый вопрос"
_RESULT = re.compile(r"^\W*Итог для владельца:\W*(\S.*)$", re.IGNORECASE | re.MULTILINE)
_REST = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?Не закрывать:[ \t]*(\S[^\r\n]*)\r?$", re.IGNORECASE | re.MULTILINE)
PLAIN = "Изменение по этой карточке проверено, выпущено и работает."
NEXT_STEP = "broker_next_step"


async def continue_after(s: AsyncSession, row: Task, released: Iterable[Pull]) -> bool:
    """Только явная просьба последнего прогона для выпущенного PR. Список шагов сам по себе не блокирует итог."""
    latest = await s.scalar(select(Event.data).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "progress",
        Event.data["broker_run"]["state"].as_string() == "settled").order_by(Event.id.desc()).limit(1))
    mark = (latest or {}).get("broker_run") or {}
    return mark.get("submit") == "next" and known((mark.get("handed") or {}).get("pr")) in released


def _allowed(text: str) -> str | None:
    try:
        return owner_result_text(text)
    except ValueError:
        return None


def _last(pattern: re.Pattern[str], texts: Iterable[str]) -> str | None:
    found = [match for text in texts for match in pattern.findall(text)]
    return found[-1].strip() if found else None


def result(texts: list[str], title: str | None) -> str:
    """Слова исполнителя, иначе название карточки, иначе общая фраза: технический текст владельцу не уходит."""
    said = _last(_RESULT, texts)
    name = (title or "").strip().rstrip(".")
    return (said and _allowed(said)) or (name and _allowed(f"Выпущено и работает: {name}.")) or PLAIN


def rest_of(pull_body: str | None) -> str | None:
    return _last(_REST, [pull_body or ""])


async def owner_text(s: AsyncSession, row: Task, pull_body: str | None, rests: Iterable[str]) -> tuple[str, str | None]:
    """(итог, что осталось). Журнал новее описаний PR, поэтому он решает. rests: остатки из описаний всех PR карточки."""
    journal = [text for text in await s.scalars(select(Event.text).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind.in_(("progress", "review", "released")))
        .order_by(Event.id)) if text]
    return result([pull_body or "", *journal], row.title), _last(_REST, journal) or "; ".join(rests) or None
