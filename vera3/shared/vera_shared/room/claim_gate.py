"""Ворота новой аренды (дизайн §3): одна проверка для `claim`, `next` и `accept`.

Зовётся под блокировкой строки задачи. Возвращает первый отказ или None.
Продление своей живой аренды ворота не проходит (S1). Коды — в
`docs/agent-room.md`. Истёкшая аренда выдаётся сразу, пауза держателя `claim` не мешает.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office.executors.broker_marks import open_mark, run_name
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, pm_rows
from vera_shared.room.owner_block import (
    BY_HOLDER,
    BY_OWNER,
    answer_was_requeued,
    owner_wait,
    pause_state,
    snooze_until,
)
from vera_shared.room.question_view import load_questions, question_dict
from vera_shared.room.release_wait import release_ref
from vera_shared.room.task_status import FINAL_STATUSES

Via = Literal["claim", "next", "accept"]


@dataclass(frozen=True)
class GateRefusal:
    code: str
    detail: str

    @property
    def message(self) -> str:
        return f"{self.code}: {self.detail}"


def _live(row: RoomTaskRow, now: datetime) -> bool:
    return bool(row.lease_holder and row.lease_until and row.lease_until > now)


async def _question_states(s: AsyncSession, row: RoomTaskRow) -> set[str]:
    rows = (await s.execute(select(RoomTaskQuestionRow.status).where(
        RoomTaskQuestionRow.room == row.room, RoomTaskQuestionRow.task_id == row.task_id,
        RoomTaskQuestionRow.status.in_(("open", "answered"))).distinct())).scalars().all()
    return set(rows)


def _lease_refusal(row: RoomTaskRow, now: datetime, *, agent: str, via: Via) -> GateRefusal | None:
    tid = row.task_id
    if via == "accept":
        if row.pending_handoff_to != agent:
            return GateRefusal("held", f"handoff of {tid!r} is not offered to {agent}")
        return None
    if _live(row, now) and row.lease_holder != agent:
        return GateRefusal("held", f"task {tid!r} is held by {row.lease_holder} "
                           f"until {row.lease_until.isoformat()}Z")  # type: ignore[union-attr]
    return None


async def broker_run_refusal(s: AsyncSession, row: RoomTaskRow) -> GateRefusal | None:
    """Незакрытый прогон брокера: карточку не берут и не передают в обход него."""
    if (mark := await open_mark(s, row.room, row.task_id)) is None:
        return None
    return GateRefusal("broker_run_open", f"task {row.task_id!r} has an unfinished "
                       f"{run_name(mark)}; a broker executor finishes it if those are switched on "
                       "and the card is open, otherwise the owner checks it at the broker and "
                       "closes it on the card page")


async def check_new_lease(s: AsyncSession, row: RoomTaskRow, now: datetime, *, agent: str,
                          via: Via, broker_offer: bool = False) -> GateRefusal | None:
    """Первый отказ новой аренды или None.
    `broker_offer` — офер диспетчера: карточку с незакрытым прогоном он даёт только `broker-*`."""
    tid = row.task_id
    if row.status in FINAL_STATUSES:
        return GateRefusal("final", f"task {tid!r} is {row.status}; open a new task_id")
    if (refusal := _lease_refusal(row, now, agent=agent, via=via)) is not None:
        return refusal
    if getattr(row, "recovery_hold", False):
        return GateRefusal("recovery_hold", f"task {tid!r} awaits the owner's start decision "
                           "after recover")
    pauses = await pause_state(s, row.room, tid)
    if pauses[BY_OWNER]:
        return GateRefusal("paused", f"task {tid!r} is paused by the owner; "
                           "only the owner's resume allows a new lease")
    until = await snooze_until(s, row.room, tid)
    if until and until > now:
        return GateRefusal("paused", f"task {tid!r} is deferred by the owner until {until.isoformat()}Z")
    if pauses[BY_HOLDER] and via != "claim":
        return GateRefusal("paused", f"task {tid!r} is paused; resume it before a new lease")
    states = await _question_states(s, row)
    if "open" in states:
        return GateRefusal("owner_question", f"task {tid!r} has a question awaiting the owner")
    # next отдаёт ответ вместе с карточкой; офер и передача текста ответа не несут
    if "answered" in states and via != "claim" and (
            via == "accept" or broker_offer or not await answer_was_requeued(s, row)):
        return GateRefusal("answer_unacked", f"task {tid!r} has an answer not yet acked by "
                           "the executor; only an explicit claim continues it")
    if owner_wait(row):
        return GateRefusal("owner_wait", f"task {tid!r} waits for the owner's decision; "
                           "only the owner's wait/resolve lifts it")
    if (await pm_rows(s, [row])).get((row.room, tid), {}).get("estimate_pending") is True:
        return GateRefusal("pm_estimate_pending", MISSING_ESTIMATE)
    if via != "claim" and (pr := release_ref(row)):
        return GateRefusal("release_wait", f"task {tid!r} awaits review or release of {pr.short}")
    return None if broker_offer else await broker_run_refusal(s, row)


async def answered_questions(s: AsyncSession, row: RoomTaskRow) -> list[dict[str, Any]]:
    """Вопросы в `answered` с ответами — отдаются в выдаче `claim` и `next` (§2.8)."""
    return [{"qid": q.qid, "question": q.question,
             "answers": question_dict(q, answers)["answers"]}
            for q, answers in await load_questions(s, row.room, row.task_id)
            if q.status == "answered"]
