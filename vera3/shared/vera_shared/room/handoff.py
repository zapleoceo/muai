"""Передача задачи другому агенту: предложение держателя и подтверждение получателя.

Аренда остаётся у отправителя до приёма. Приём переносит её получателю с
fencing_token+1, так что старый токен отправителя сразу становится устаревшим.
Отказ и отмена — тоже события `handoff_offer` с `data.action` = decline/cancel
(отдельного вида в CHECK нет, миграция не нужна).
"""
from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import file_barrier, pm_lease_refusal
from vera_shared.office.executors.broker_reservations import take_turn
from vera_shared.office.pick import reserve
from vera_shared.room import estimate
from vera_shared.room.claim_gate import answered_questions, broker_run_refusal, check_new_lease
from vera_shared.room.lease_check import LeaseIdentity, resolve_instance
from vera_shared.room.messages import add_message
from vera_shared.room.personal import plain_agent
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row, require_lease
from vera_shared.room.task_status import IN_PROGRESS, OPEN
from vera_shared.room.tasks import _locked, clear_holder_wait, task_dict
from vera_shared.room.transitions import HANDOFF, By, drop_lease, give_lease, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for
from vera_shared.voice_help.policy import AGENT as VOICE_AGENT

DEFAULT_HANDOFF_LEASE_S = 900

#: проверки получателя под той же блокировкой строки, перед арендой: вернуть данные для
#: события приёма или отказать исключением HandoffError
Admit = Callable[[AsyncSession, RoomTaskRow, LeaseIdentity | None], Awaitable[dict[str, Any]]]


class HandoffError(RuntimeError):
    """Передача невозможна: нет предложения, оно не тебе или уже есть другое."""


def _pending(row: Any, task_id: str) -> str:
    if row is None or not row.pending_handoff_to:
        raise HandoffError(f"no pending handoff on {task_id!r}")
    return row.pending_handoff_to


async def _attempt(s: Any, room: str, task_id: str, to: str, offered: str | None,
                   *, lookup: bool = False) -> dict[str, Any]:
    """Read the latest addressed offer under the same task lock as acceptance."""
    event = RoomTaskEventRow
    stmt = (select(event.data).where(event.room == room, event.task_id == task_id,
            event.kind == "handoff_offer", event.data["action"].as_string() == "offer",
            event.data["to"].as_string() == to).order_by(event.id.desc()).limit(2))
    attempts = (await s.execute(stmt)).scalars().all()
    latest = attempts[0].get("offer_id") if attempts else None
    if offered is not None and offered != latest:
        raise HandoffError("stale offer_id: check the latest addressed request")
    if not lookup and latest and len(attempts) > 1 and offered is None:
        raise HandoffError("offer_id required for a repeated handoff to this agent")
    return attempts[0] if attempts else {}


async def active_offer_id(room: str, task_id: str, to: str) -> str | None:
    """Internal dispatcher recovery after restart. A later re-offer invalidates the result."""
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if _pending(row, task_id) != to:
            raise HandoffError("recipient changed")
        return (await _attempt(s, room, task_id, to, None, lookup=True)).get("offer_id")


async def offer(*, room: str, task_id: str, agent: str, fencing_token: int, to_agent: str,
                note: str | None = None, instance: str | None = None,
                estimate_hours: float | str | None = None,
                owner_check: Callable[[RoomTaskRow], None] | None = None) -> dict[str, Any]:
    to_agent = plain_agent(to_agent) or to_agent
    if to_agent == agent:
        raise ValueError("cannot hand off a task to yourself")
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance)
        if await attestation_for(s, room, task_id):
            raise HandoffError("attested task cannot be handed off")
        if row.pending_handoff_to:
            raise HandoffError(f"task {task_id!r} already offered to "
                               f"{row.pending_handoff_to}; cancel first")
        if owner_check:
            owner_check(row)
        elif refusal := await broker_run_refusal(s, row):
            raise HandoffError(refusal.message)  # получатель всё равно не смог бы принять
        proposed = row.estimate_hours if estimate_hours is None else estimate.hours(estimate_hours)
        offer_id = f"handoff-{uuid.uuid4().hex}"
        data: dict[str, Any] = {"action": "offer", "to": to_agent, "offer_id": offer_id}
        if proposed is not None:
            data["estimate_hours"] = proposed
        row.pending_handoff_to = to_agent
        row.updated_at = utc_naive_now()
        if owner_check:
            data["initiated_by"] = "owner"
            refusal = await check_new_lease(s, row, row.updated_at, agent=to_agent,
                                            via="accept")
            if refusal:
                raise HandoffError(refusal.message)
        await record_event(s, room=room, task_id=task_id, kind="handoff_offer", agent=agent,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=fencing_token, text=note,
                           data=data)
        body = f"Передаю задачу {task_id}" + (f": {note}" if note else "")
        body += estimate.label(proposed)
        await add_message(s, room=room, message_id=offer_id,
                          from_agent=agent, to_agent=to_agent, task_id=task_id,
                          body=body, status="request")
        await s.refresh(row)
        return {**task_dict(row), "offer_id": offer_id, "offered_estimate_hours": proposed}


async def accept(*, room: str, task_id: str, agent: str, session: str | None = None,
                 account: str | None = None,
                 lease_seconds: int = DEFAULT_HANDOFF_LEASE_S, offer_id: str | None = None,
                 instance: str | None = None, admit: Admit | None = None) -> dict[str, Any]:
    async with get_session() as s:
        await take_turn(s, always=admit is not None)
        await file_barrier.enter(s)
        identity = await resolve_instance(s, agent, instance)
        row = await _locked(s, room, task_id)
        if await attestation_for(s, room, task_id):
            raise HandoffError("attested task cannot be handed off")
        if _pending(row, task_id) != agent:
            raise HandoffError(f"handoff of {task_id!r} is not offered to {agent}")
        now = utc_naive_now()
        sender = row.lease_holder
        proposal = await _attempt(s, room, task_id, agent, offer_id)
        current = proposal.get("offer_id")
        # ворота §3: final, пауза любого вида, вопрос без ответа, ожидание владельца
        if (refusal := await check_new_lease(s, row, now, agent=agent, via="accept")) is not None:
            raise HandoffError(refusal.message)
        if reason := await pm_lease_refusal.refusal(s, row, now, agent, session, identity,
                                             chosen=proposal.get("initiated_by") == "owner"):
            raise HandoffError(reason)
        # Vera hands a voice request over by herself: new work, so the quota threshold applies.
        if sender == VOICE_AGENT and identity and await reserve.short(s, identity.instance_id, now):
            raise HandoffError("quota_reserve: остаток лимита подписки меньше порога.")
        taker = file_barrier.Taker(agent, identity.instance_id if identity else None, session)
        if reason := await file_barrier.refusal(s, row, taker, via="handoff"):
            raise HandoffError(reason)
        admitted = await admit(s, row, identity) if admit else {}
        give_lease(row, agent, until=now + timedelta(seconds=lease_seconds), session=session, account=account,
                   instance=identity.instance_id if identity else None, epoch=identity.epoch if identity else None)
        drop_lease(row, HANDOFF)
        if row.status == OPEN:  # blocked остаётся blocked (S6)
            move(row, IN_PROGRESS, by=By.ACCEPT)
        clear_holder_wait(row)
        row.updated_at = row.holder_seen_at = now
        data: dict[str, Any] = {"from": sender, "offer_id": current, **admitted}
        if identity:
            data["instance_id"] = identity.instance_id
        proposed = proposal.get("estimate_hours")
        if proposed is not None and proposed != row.estimate_hours:
            data.update(previous_estimate_hours=row.estimate_hours, estimate_hours=proposed)
            row.estimate_hours = proposed
        await record_event(s, room=room, task_id=task_id, kind="handoff_accept", agent=agent,
                           session=session, account=account, fencing_token=row.fencing_token,
                           data=data)
        recipient = row.created_by or sender
        if recipient:
            detail = f" ({session})" if session else ""
            await add_message(s, room=room, message_id=f"accepted-{uuid.uuid4().hex}",
                              from_agent=agent, to_agent=recipient, task_id=task_id,
                              in_reply_to=current, status="info",
                              body=f"Задачу {task_id} принял {agent}{detail}. Аренда №{row.fencing_token}."
                                   + estimate.label(row.estimate_hours))
        await s.refresh(row)
        answered = await answered_questions(s, row)
        return {**task_dict(row), "offer_id": current,
                **({"answered_questions": answered} if answered else {})}


async def _clear(room: str, task_id: str, agent: str, action: str,
                 fencing_token: int | None, reason: str | None,
                 instance: str | None = None, offer_id: str | None = None,
                 tell_sender: bool = False) -> dict[str, Any]:
    async with get_session() as s:
        if action == "cancel":  # a late sender renews his lease, and the barrier comes before the row
            await file_barrier.enter(s)
        row = await _locked(s, room, task_id)
        to = _pending(row, task_id)
        if action == "decline" and to != agent:
            raise HandoffError(f"handoff of {task_id!r} is not offered to {agent}")
        if action == "cancel":
            await require_lease(s, row, room, task_id, agent, fencing_token or 0,
                                await resolve_instance(s, agent, instance))
        current = (await _attempt(s, room, task_id, to, offer_id)).get("offer_id")
        drop_lease(row, HANDOFF)
        row.updated_at = utc_naive_now()
        await record_event(s, room=room, task_id=task_id, kind="handoff_offer", agent=agent,
                           fencing_token=row.fencing_token, text=reason,
                           data={"action": action, "to": to, "offer_id": current})
        if tell_sender and row.lease_holder:
            await add_message(s, room=room, message_id=f"declined-{uuid.uuid4().hex}",
                              from_agent=agent, to_agent=row.lease_holder, task_id=task_id,
                              in_reply_to=current, status="info",
                              body=f"Задачу {task_id} не принял {agent}: {reason}. "
                                   "Передача снята, карточка осталась у тебя.")
        await s.refresh(row)
        return task_dict(row)


async def decline(*, room: str, task_id: str, agent: str,
                  reason: str | None = None, offer_id: str | None = None,
                  tell_sender: bool = False) -> dict[str, Any]:
    """tell_sender: причина уходит держателю сообщением, а не только в журнал карточки."""
    return await _clear(room, task_id, agent, "decline", None, reason, offer_id=offer_id,
                        tell_sender=tell_sender)


async def cancel(*, room: str, task_id: str, agent: str, fencing_token: int,
                 reason: str | None = None, instance: str | None = None,
                 offer_id: str | None = None) -> dict[str, Any]:
    return await _clear(room, task_id, agent, "cancel", fencing_token, reason, instance, offer_id)
