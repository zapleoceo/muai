"""Допуск одной карточки к выдаче под блокировкой: статус, зависимости, проверка, ворота §3."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.review_guard import under_review
from vera_shared.room.tasks import _unconfirmed_voice
from vera_shared.voice_help.attest_state import attestation_for


async def _deps_done(s: AsyncSession, row: RoomTaskRow) -> bool:
    deps = set(row.depends_on or [])
    if not deps:
        return True
    done = (await s.execute(select(RoomTaskRow.task_id).where(
        RoomTaskRow.room == row.room, RoomTaskRow.task_id.in_(deps),
        RoomTaskRow.status == "done"))).scalars().all()
    return len(set(done)) == len(deps)


async def _still_eligible(s: AsyncSession, row: RoomTaskRow, now: Any, agent: str, *,
                          broker_offer: bool = False, named: bool = False) -> bool:
    """named: карточка назначена этой сессии, и ручная выдача её от неё не прячет."""
    if await attestation_for(s, row.room, row.task_id):
        return False
    if _unconfirmed_voice(row.refs):
        return False
    if (row.status != "open" or not (row.auto_pickup or named)
            or (row.lease_holder and row.lease_until and row.lease_until > now)):
        return False
    if (row.pending_handoff_to or (row.waiting_until and row.waiting_until > now)
            or await under_review(s, row)):
        return False
    if not await _deps_done(s, row):
        return False
    # PM probes check_new_lease itself. Keep this reservation outside that gate and explicit claims.
    from vera_shared.office.pm_admission import reserved_for_pm

    if await reserved_for_pm(s, row, now):
        return False
    # ворота §3 под блокировкой: recovery_hold, паузы, вопрос, ответ без ack, ожидание владельца
    return await check_new_lease(s, row, now, agent=agent, via="next",
                                 broker_offer=broker_offer) is None
