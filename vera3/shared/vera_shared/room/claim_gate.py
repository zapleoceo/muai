"""Ворота новой аренды (дизайн §3): одна проверка для `claim`, `next` и `accept`.

Зовётся под блокировкой строки задачи. Возвращает первый отказ или None.
Продление своей живой аренды ворота не проходит (S1). Коды и режимы — в
`docs/agent-room.md`; в режиме `off` действует только то, что одобрено владельцем,
остальное (истёкшая аренда -> `held_expired`/`recovery_pending`, пауза держателя для `claim`)
остаётся статус-кво (F1, F2, F8).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office.executors.broker_marks import open_mark, run_name
from vera_shared.room.owner_block import BY_HOLDER, BY_OWNER, owner_wait, pause_state, snooze_until
from vera_shared.room.question_view import load_questions, question_dict
from vera_shared.room.single_executor import Mode, single_executor_mode

Via = Literal["claim", "next", "accept"]
FINAL_STATUSES = ("done", "cancelled")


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


def answer_waits(now: datetime) -> Any:
    """SQL: владелец ответил на все вопросы заблокированной карточки, и её больше ничто не держит.
    Возврат карточки после ответа значит, что исполнитель ответ видел и ждёт другого события."""
    task, q, event = RoomTaskRow, RoomTaskQuestionRow, RoomTaskEventRow
    later = aliased(event)

    def asked(status: str) -> Any:
        return exists().where(q.room == task.room, q.task_id == task.task_id, q.status == status)

    returned = exists().where(
        event.room == task.room, event.task_id == task.task_id, event.kind == "released",
        ~exists().where(later.room == event.room, later.task_id == event.task_id,
                        later.kind == "answered", later.id > event.id).correlate(event))
    return and_(task.status == "blocked", asked("answered"), ~asked("open"), ~returned,
                task.waiting_decision_owner.is_(None),
                or_(and_(task.waiting_reason.is_(None), task.waiting_until.is_(None)),
                    task.waiting_until <= now))


async def answer_ready(s: AsyncSession, row: RoomTaskRow, now: datetime) -> bool:
    """То же условие для одной карточки, перед выдачей под её блокировкой."""
    return bool(await s.scalar(select(RoomTaskRow.task_id).where(
        RoomTaskRow.room == row.room, RoomTaskRow.task_id == row.task_id, answer_waits(now))))


def _lease_refusal(row: RoomTaskRow, now: datetime, *, agent: str, via: Via,
                   sender: str | None, mode: Mode) -> GateRefusal | None:
    tid = row.task_id
    if via == "accept":
        # §3.1: принять можно, только пока аренда отправителя жива и предложена именно агенту
        if row.pending_handoff_to != agent:
            return GateRefusal("held", f"handoff of {tid!r} is not offered to {agent}")
        if mode != "off" and not (_live(row, now) and row.lease_holder == sender):
            return GateRefusal("held_expired", f"the lease of the sender of {tid!r} expired; "
                               "the sender renews it and offers again")
        return None
    if _live(row, now):
        if row.lease_holder != agent:
            return GateRefusal("held", f"task {tid!r} is held by {row.lease_holder} "
                               f"until {row.lease_until.isoformat()}Z")  # type: ignore[union-attr]
        return None
    if mode != "off" and row.lease_holder:
        # без ключа (в B1 ключей ещё нет) истёкшая аренда — recovery_pending; с хешем — held_expired
        hashed = bool(getattr(row, "lease_key_hash", None))
        return GateRefusal("held_expired" if hashed else "recovery_pending",
                           f"task {tid!r}: the previous holder's lease expired; "
                           "only the owner's recover lets a new run continue")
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
                          via: Via, sender: str | None = None,
                          mode: Mode | None = None,
                          broker_offer: bool = False,
                          resume_answered: bool = False) -> GateRefusal | None:
    """Первый отказ новой аренды или None. `mode=None` — режим флага (в B1 всегда `off`).
    `broker_offer` — офер диспетчера: карточку с незакрытым прогоном он даёт только `broker-*`.
    `resume_answered` — вызывающий проверил `answer_ready` и отдаст ответ владельца вместе с карточкой."""
    mode = mode or single_executor_mode()
    tid = row.task_id
    if row.status in FINAL_STATUSES:
        return GateRefusal("final", f"task {tid!r} is {row.status}; open a new task_id")
    if (refusal := _lease_refusal(row, now, agent=agent, via=via, sender=sender,
                                  mode=mode)) is not None:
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
    # пауза держателя: next/accept отказывали и раньше; для claim это новое и только для `on`
    if pauses[BY_HOLDER] and (via != "claim" or mode != "off"):
        return GateRefusal("paused", f"task {tid!r} is paused; resume it before a new lease")
    states = await _question_states(s, row)
    if "open" in states:
        return GateRefusal("owner_question", f"task {tid!r} has a question awaiting the owner")
    if "answered" in states and via != "claim" and not (via == "next" and resume_answered):
        return GateRefusal("answer_unacked", f"task {tid!r} has an answer not yet acked by "
                           "the executor; this route cannot hand it over")
    if owner_wait(row):
        return GateRefusal("owner_wait", f"task {tid!r} waits for the owner's decision; "
                           "only the owner's wait/resolve lifts it")
    return None if broker_offer else await broker_run_refusal(s, row)


async def answered_questions(s: AsyncSession, row: RoomTaskRow) -> list[dict[str, Any]]:
    """Вопросы в `answered` с ответами — отдаются в выдаче `claim` (§2.8)."""
    return [{"qid": q.qid, "question": q.question,
             "answers": question_dict(q, answers)["answers"]}
            for q, answers in await load_questions(s, row.room, row.task_id)
            if q.status == "answered"]
