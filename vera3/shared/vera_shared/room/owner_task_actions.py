"""Действия владельца, которые двигают зависшую задачу: продолжить, отложить, отменить.

Как и пауза (`owner_actions`), идут без аренды и fencing-токена: владелец — не держатель,
а единственный, кто вправе распорядиться любой задачей. Каждое действие — одна запись
журнала с `data.by="owner"` и каналом (`via`); повтор того же действия ничего не пишет.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.office import pm_models
from vera_shared.room.owner_actions import FINAL_STATUSES, OWNER_AGENT, _clean_reason
from vera_shared.room.owner_block import (
    BY_OWNER,
    clear_all_wait,
    owner_wait,
    pause_state,
    snooze_until,
)
from vera_shared.room.owner_block import SNOOZE_ACTION as SNOOZE_ACTION
from vera_shared.room.source_kind import HUMAN, writing_as
from vera_shared.room.stall_rules import SNOOZE
from vera_shared.room.task_cancel import apply_cancel
from vera_shared.room.task_events import record_event
from vera_shared.room.task_view import task_dict
from vera_shared.room.tasks import TaskBusy, TaskNotFound, _locked
from vera_shared.room.transitions import LEASE, By, return_to_queue
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


def _who(actor: str, via: str) -> dict[str, Any]:
    return {"by": BY_OWNER, "actor": actor, "via": via}


async def cancel_by_owner(*, room: str, task_id: str, reason: str,
                          actor: str = OWNER_AGENT, via: str = "dashboard",
                          expected_updated_at: str | None = None) -> dict[str, Any]:
    """Отмена любой незавершённой задачи, в том числе под чужой арендой: её держатель
    при следующей записи получит StaleLease. Аттестованная задача — только через dot."""
    reason = _clean_reason(reason)
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None:
            raise TaskNotFound(room, task_id)
        if expected_updated_at is not None and row.updated_at.isoformat() != expected_updated_at:
            raise TaskBusy("task changed since confirmation")
        if row.status == "cancelled":
            return {**task_dict(row), "changed": False}
        if row.status == "done":
            raise TaskBusy(f"task {task_id!r} is already done")
        if await attestation_for(s, room, task_id):
            raise TaskBusy("attested task is cancelled through dot, not by the owner button")
        with writing_as(HUMAN):
            await apply_cancel(s, row, agent=OWNER_AGENT, fencing_token=row.fencing_token,
                               reason=reason, extra=_who(actor, via))
        await s.refresh(row)
        return {**task_dict(row), "changed": True}


async def continue_by_owner(*, room: str, task_id: str, reason: str,
                            actor: str = OWNER_AGENT, via: str = "dashboard") -> dict[str, Any]:
    """«Продолжить»: задача возвращается в пул (`open`, `auto_pickup`), пауза владельца
    и непросроченное ожидание, чьё бы оно ни было, снимаются. Чужую живую аренду не трогает —
    у задачи уже есть исполнитель."""
    reason = _clean_reason(reason)
    now = utc_naive_now()
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None:
            raise TaskNotFound(room, task_id)
        if row.status in FINAL_STATUSES:
            raise TaskBusy(f"task {task_id!r} is already {row.status}")
        if row.lease_holder and row.lease_until and row.lease_until > now:
            raise TaskBusy(f"task {task_id!r} is held by {row.lease_holder}")
        paused = (await pause_state(s, room, task_id))[BY_OWNER]
        pinned = await pm_models.owner_assigned(s, row)
        until = await snooze_until(s, room, task_id)
        waiting = owner_wait(row) or bool(row.waiting_until and row.waiting_until > now)
        reopen = (row.status != "open" or (not row.auto_pickup and not pinned)
                  or waiting or bool(until and until > now))
        if waiting:
            was = {"decision_owner": row.waiting_decision_owner, "reason": row.waiting_reason,
                   "until": row.waiting_until.isoformat() if row.waiting_until else None}
            clear_all_wait(row)
            await record_event(s, room=room, task_id=task_id, kind="wait_resolved", agent=OWNER_AGENT,
                               fencing_token=row.fencing_token, text=reason,
                               data={**_who(actor, via), "reason": reason, "was": was},
                               source_kind=HUMAN)
        if paused:
            await record_event(s, room=room, task_id=task_id, kind="resumed", agent=OWNER_AGENT,
                               fencing_token=row.fencing_token, text=reason,
                               data={**_who(actor, via), "reason": reason},
                               source_kind=HUMAN)
        if reopen:
            prior = return_to_queue(row, by=By.OWNER_CONTINUE, reset=LEASE, now=now)
            row.auto_pickup = not pinned
            await record_event(s, room=room, task_id=task_id, kind="unblocked", agent=OWNER_AGENT,
                               fencing_token=row.fencing_token, text=reason,
                               data={**_who(actor, via), "reason": reason,
                                     "prior_status": prior, "auto_pickup": row.auto_pickup},
                               source_kind=HUMAN)
        if paused or reopen:
            row.updated_at = now
            await s.flush()  # refresh ниже перечитывает строку: без flush правка пропала бы
        await s.refresh(row)
        return {**task_dict(row), "changed": paused or reopen}


async def snooze_by_owner(*, room: str, task_id: str, reason: str,
                          span: timedelta = SNOOZE, actor: str = OWNER_AGENT,
                          via: str = "dashboard", request_id: str | None = None) -> dict[str, Any]:
    """«Ждать»: задача уходит с пульта до `until`; статус и аренда не меняются,
    `updated_at` тоже — иначе отсрочка молча удлинялась бы на порог зависания.
    Повтор с тем же `request_id` возвращает прежнюю отсрочку."""
    reason = _clean_reason(reason)
    until = utc_naive_now() + span
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None:
            raise TaskNotFound(room, task_id)
        if row.status in FINAL_STATUSES:
            raise TaskBusy(f"task {task_id!r} is already {row.status}")
        prior = await s.scalar(select(Event.data).where(
            Event.room == room, Event.task_id == task_id, Event.kind == "watchdog_action",
            Event.agent == OWNER_AGENT, Event.data["request_id"].as_string() == request_id)) if request_id else None
        if prior is not None:
            return {**task_dict(row), "changed": True, "snoozed_until": prior["until"]}
        await record_event(s, room=room, task_id=task_id, kind="watchdog_action",
                           agent=OWNER_AGENT, fencing_token=row.fencing_token, text=reason,
                           data={**_who(actor, via), "action": SNOOZE_ACTION,
                                 "until": until.isoformat(), "reason": reason,
                                 **({"request_id": request_id} if request_id else {})},
                           source_kind=HUMAN)
        await s.refresh(row)
        return {**task_dict(row), "changed": True, "snoozed_until": until.isoformat()}
