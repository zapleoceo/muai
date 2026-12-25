"""SQL сторожа карточек: кандидаты, журнал «сделал бы» (office_guard_hits) и правки карточки.

События сторожа пишутся с source_kind=service (079): пульт не считает его исполнителем."""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_guards import OfficeGuardHitRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.janitor.rules import WAIT_FOR, Verdict
from vera_shared.room.messages import add_message
from vera_shared.room.review_guard import review_condition
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.transitions import HANDOFF, LEASE, By, return_to_queue

JANITOR_KEY = "task_janitor"
ACTOR = "janitor"
NOTES_WINDOW_LIMIT = 500


async def live_rows(s: AsyncSession) -> list[RoomTaskRow]:
    return list((await s.execute(select(RoomTaskRow).where(
        RoomTaskRow.status.in_(("open", "in_progress")), ~review_condition()))).scalars())


async def row_for_update(s: AsyncSession, room: str, task_id: str) -> RoomTaskRow | None:
    return await s.get(RoomTaskRow, (room, task_id), with_for_update=True)


async def seen_keys(s: AsyncSession, task_ids: Iterable[str]) -> set[tuple[str, str, str]]:
    """(room, task_id, отпечаток) прежних вердиктов по этим карточкам: о том же не пишем."""
    ids = set(task_ids)
    if not ids:
        return set()
    rows = (await s.execute(select(OfficeGuardHitRow.room, OfficeGuardHitRow.task_id,
                                   OfficeGuardHitRow.data).where(
        OfficeGuardHitRow.guard_key == JANITOR_KEY,
        OfficeGuardHitRow.task_id.in_(ids)))).all()
    return {(room or "", task_id or "", str((data or {}).get("key", "")))
            for room, task_id, data in rows}


async def insert_hit(s: AsyncSession, room: str, task_id: str, verdict: Verdict, *,
                     mode: str, applied: bool) -> None:
    s.add(OfficeGuardHitRow(
        guard_key=JANITOR_KEY, mode=mode, room=room, task_id=task_id, actor=ACTOR,
        action=verdict.kind, would_block=False,
        data={"reason": verdict.reason, "key": verdict.key, "applied": applied,
              "evidence": verdict.evidence, "close_as": verdict.close_as,
              "decision_owner": verdict.decision_owner}))
    await s.flush()


async def latest_hits(s: AsyncSession, pairs: Iterable[tuple[str, str]],
                      ) -> dict[tuple[str, str], OfficeGuardHitRow]:
    wanted = set(pairs)
    if not wanted:
        return {}
    rows = (await s.execute(select(OfficeGuardHitRow).where(
        OfficeGuardHitRow.guard_key == JANITOR_KEY,
        OfficeGuardHitRow.task_id.in_({t for _, t in wanted})).order_by(
            OfficeGuardHitRow.id.desc()).limit(NOTES_WINDOW_LIMIT))).scalars().all()
    out: dict[tuple[str, str], OfficeGuardHitRow] = {}
    for row in rows:
        pair = (row.room or "", row.task_id or "")
        if pair in wanted and pair not in out:
            out[pair] = row
    return out


async def return_to_pool(s: AsyncSession, row: RoomTaskRow, verdict: Verdict,
                         now: datetime) -> None:
    """Как reopen сторожа задач: fencing_token прежний, записи пропавшего держателя отвергаются."""
    await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       agent=ACTOR, source_kind=SERVICE, fencing_token=row.fencing_token,
                       text=verdict.reason,
                       data={"action": verdict.kind, **verdict.evidence})
    return_to_queue(row, by=By.JANITOR, reset=(*LEASE, *HANDOFF), now=now)


async def set_waiting(s: AsyncSession, row: RoomTaskRow, verdict: Verdict,
                      now: datetime) -> None:
    row.waiting_until, row.waiting_reason = now + WAIT_FOR, f"Сторож: {verdict.reason}"
    row.waiting_decision_owner, row.updated_at = verdict.decision_owner, now
    await record_event(s, room=row.room, task_id=row.task_id, kind="waiting", agent=ACTOR,
                       source_kind=SERVICE,
                       fencing_token=row.fencing_token, text=verdict.reason,
                       data={"until_seconds": int(WAIT_FOR.total_seconds()),
                             "decision_owner": verdict.decision_owner, "by": ACTOR})


async def propose_close(s: AsyncSession, row: RoomTaskRow, verdict: Verdict,
                        body: str) -> None:
    """Одно сообщение в карточку создателю; сама карточка не меняется."""
    await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       agent=ACTOR, source_kind=SERVICE, fencing_token=row.fencing_token,
                       text=verdict.reason,
                       data={"action": verdict.kind, "close_as": verdict.close_as,
                             **verdict.evidence})
    await add_message(s, room=row.room, message_id=f"janitor-{uuid.uuid4().hex[:16]}",
                      from_agent=ACTOR, to_agent=row.created_by, task_id=row.task_id,
                      body=body, status="request")
