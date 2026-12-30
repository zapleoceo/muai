"""Условия SQL очереди комнаты: живая аренда, ожидание, нерешённый вопрос, кто может взять карточку."""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, func, or_

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.self_pickup import in_self_pickup
from vera_shared.room.question_wait import question_waiting
from vera_shared.room.task_fields import ASSIGNED


def _no_live_lease(now: Any) -> Any:
    return or_(RoomTaskRow.lease_holder.is_(None), RoomTaskRow.lease_until.is_(None),
               RoomTaskRow.lease_until <= now)


def _not_waiting(now: Any) -> Any:
    return or_(RoomTaskRow.waiting_until.is_(None), RoomTaskRow.waiting_until <= now)


def _unresolved_question() -> Any:
    """Ожидание открытого вопроса держит выдачу до возврата PM. Отвеченный вопрос её не держит."""
    return question_waiting(RoomTaskRow.room, RoomTaskRow.task_id)


def _takeable(label: str | None) -> Any:
    automatic = RoomTaskRow.auto_pickup.is_(True)
    if not label:
        return automatic
    return or_(automatic, and_(
        RoomTaskRow.responsible == label, in_self_pickup(RoomTaskRow.project),
        func.coalesce(RoomTaskRow.waiting_reason, "").in_(("", ASSIGNED))))
