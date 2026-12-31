"""Связь между двумя карточками, которую ставит или убирает владелец."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import validate_depends_on
from vera_shared.room.task_links import validate_links
from vera_shared.room.task_number import task_number
from vera_shared.room.tasks import TaskBusy, TaskNotFound

NAMES = {"needs": "ждёт карточку", "blocks": "блокирует карточку", "related": "связана с карточкой",
         "duplicate": "дубль карточки", "duplicated_by": "повторена карточкой"}


class LinkBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    number: int = Field(ge=1, le=2**62)
    relation: Literal["needs", "blocks", "related", "duplicate", "duplicated_by"]
    remove: bool = False


async def _by_number(db: AsyncSession, room: str, number: int) -> str:
    """Номер карточки это номер её первой записи в журнале."""
    found = await db.scalar(select(Event.task_id).where(Event.id == number, Event.room == room))
    if found is None or await task_number(db, room, found) != number:
        raise TaskNotFound(room, f"№{number}")
    return found


def _wait(row: RoomTaskRow, other: str, remove: bool) -> None:
    kept = [dep for dep in row.depends_on or [] if dep != other]
    row.depends_on = kept if remove else validate_depends_on(row.task_id, [*kept, other])


def _link(row: RoomTaskRow, other: str, kind: str, remove: bool) -> None:
    kept = [link for link in row.links or [] if link["task_id"] != other]
    row.links = kept if remove else validate_links(row.task_id, [*kept, {"task_id": other, "kind": kind}])


async def edit_link(room: str, task_id: str, body: LinkBody) -> None:
    async with get_session() as db:
        other_id = await _by_number(db, room, body.number)
        if other_id == task_id:
            raise ValueError("Карточку нельзя связать с самой собой")
        # Обе строки берутся в одном порядке: встречные связи не ждут друг друга.
        rows = {row.task_id: row for row in await db.scalars(select(RoomTaskRow).where(
            RoomTaskRow.room == room, RoomTaskRow.task_id.in_((task_id, other_id)),
        ).order_by(RoomTaskRow.task_id).with_for_update())}
        card, other = rows[task_id], rows[other_id]
        if body.relation in ("needs", "blocks"):
            waits, wanted = (card, other) if body.relation == "needs" else (other, card)
            if not body.remove and waits.task_id in (wanted.depends_on or []):
                raise TaskBusy("Эти карточки уже связаны наоборот: они ждали бы друг друга")
            _wait(waits, wanted.task_id, body.remove)
        elif body.relation == "duplicated_by":
            _link(other, task_id, "duplicate", body.remove)
        else:
            _link(card, other_id, body.relation, body.remove)
            if body.remove and body.relation == "related":  # связь могла быть записана у соседа
                _link(other, task_id, "related", True)
        await record_event(db, room=room, task_id=task_id, agent="owner", source_kind=HUMAN, kind="metadata_updated",
                           text=f"{'Связь убрана' if body.remove else 'Связь'}: {NAMES[body.relation]} №{body.number}",
                           data={"action": "link", "relation": body.relation, "with": other_id, "removed": body.remove})
