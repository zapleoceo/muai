"""Длительности этапов голосовой просьбы из уже существующих записей — без новой схемы.

Повод — 06.12.2026, `help-vc-f0bcdb336602057d`: на стороне Веры ~3 с, а владелец
ждал 80 с. Чтобы отделять приём, ACK исполнителя и Telegram, каждая длительность
считается от своей отметки: `spoken_at` (речь), `created_at` (очередь),
`preliminary.settled_at` (первое сообщение), `dispatch-<task>` и его `ack`
(комната), `taken_at` (приём передачи), `delivery.settled_at` (квитанция финала).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.voice_help.policy import voice_dispatch_id, voice_dispatches
from vera_shared.voice_help.preliminary import PRELIMINARY_KEY


def _at(raw: object) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=None)
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _span(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds(), 1)


def stage_timings(row: VoiceCommandRow, dispatch_at: datetime | None,
                  ack_at: datetime | None) -> dict[str, float | None]:
    """Секунды по этапам; этап без отметки — None, а не ноль."""
    source = row.source or {}
    prelim = source.get(PRELIMINARY_KEY) if isinstance(source.get(PRELIMINARY_KEY), dict) else {}
    delivery = source.get("delivery") if isinstance(source.get("delivery"), dict) else {}
    receipt = _at(delivery.get("settled_at")) if delivery.get("state") == "sent" else None
    if receipt is None and source.get("execution_outcome") == "preliminary_confirmed":
        receipt = _at(prelim.get("settled_at")) if prelim.get("state") == "sent" else None
    queued = _at(row.created_at)
    return {
        "intake_s": _span(_at(row.spoken_at), queued),
        "preliminary_s": _span(queued, _at(prelim.get("settled_at"))),
        "dispatch_s": _span(queued, dispatch_at),
        "ack_s": _span(dispatch_at, ack_at),
        "accept_s": _span(dispatch_at, _at(row.taken_at)),
        "receipt_s": _span(queued, receipt),
        "total_s": _span(_at(row.spoken_at), receipt),
    }


async def dispatch_marks(room: str, task_id: str,
                         executor: str) -> tuple[datetime | None, datetime | None]:
    """Время `dispatch-<task>` и первого `ack` на него или на резервное обращение к Duet."""
    async with get_session() as s:
        dispatch_at = (await s.execute(select(RoomMessageRow.created_at).where(
            RoomMessageRow.room == room, RoomMessageRow.message_id == voice_dispatch_id(task_id),
        ).limit(1))).scalar_one_or_none()
        ack_at = (await s.execute(select(RoomMessageRow.created_at).where(
            RoomMessageRow.room == room, RoomMessageRow.status == "ack",
            or_(*(and_(RoomMessageRow.in_reply_to == request, RoomMessageRow.from_agent == agent)
                  for request, agent in voice_dispatches(task_id, executor).items())),
        ).order_by(RoomMessageRow.id).limit(1))).scalar_one_or_none()
    return _at(dispatch_at), _at(ack_at)


async def timings_for(row: VoiceCommandRow, room: str, executor: str) -> dict[str, Any]:
    if not row.task_id:
        return stage_timings(row, None, None)
    dispatch_at, ack_at = await dispatch_marks(room, row.task_id, executor)
    return stage_timings(row, dispatch_at, ack_at)
