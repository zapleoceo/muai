"""Передача задачи другому агенту: предложение держателя и подтверждение получателя.

Аренда остаётся у отправителя до приёма. Приём переносит её получателю с
fencing_token+1, так что старый токен отправителя сразу становится устаревшим.
Отказ и отмена — тоже события `handoff_offer` с `data.action` = decline/cancel
(отдельного вида в CHECK нет, миграция не нужна).
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.lease_instances import resolve_instance
from vera_shared.room.messages import add_message
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.tasks import _locked, _require_lease, clear_holder_wait, task_dict
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

DEFAULT_HANDOFF_LEASE_S = 900


class HandoffError(RuntimeError):
    """Передача невозможна: нет предложения, оно не тебе или уже есть другое."""


def _pending(row: Any, task_id: str) -> str:
    if row is None or not row.pending_handoff_to:
        raise HandoffError(f"no pending handoff on {task_id!r}")
    return row.pending_handoff_to


async def offer(*, room: str, task_id: str, agent: str, fencing_token: int, to_agent: str,
                note: str | None = None, instance: str | None = None) -> dict[str, Any]:
    if to_agent == agent:
        raise ValueError("cannot hand off a task to yourself")
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance)
        if await attestation_for(s, room, task_id):
            raise HandoffError("attested task cannot be handed off")
        if row.pending_handoff_to:
            raise HandoffError(f"task {task_id!r} already offered to "
                               f"{row.pending_handoff_to}; cancel first")
        row.pending_handoff_to = to_agent
        row.updated_at = utc_naive_now()
        await record_event(s, room=room, task_id=task_id, kind="handoff_offer", agent=agent,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=fencing_token, text=note,
                           data={"action": "offer", "to": to_agent})
        body = f"Передаю задачу {task_id}" + (f": {note}" if note else "")
        await add_message(s, room=room, message_id=f"handoff-{uuid.uuid4().hex[:16]}",
                          from_agent=agent, to_agent=to_agent, task_id=task_id,
                          body=body, status="request")
        await s.refresh(row)
        return task_dict(row)


async def accept(*, room: str, task_id: str, agent: str, session: str | None = None,
                 account: str | None = None,
                 lease_seconds: int = DEFAULT_HANDOFF_LEASE_S,
                 instance: str | None = None) -> dict[str, Any]:
    async with get_session() as s:
        identity = await resolve_instance(s, agent, instance)
        row = await _locked(s, room, task_id)
        if await attestation_for(s, room, task_id):
            raise HandoffError("attested task cannot be handed off")
        if _pending(row, task_id) != agent:
            raise HandoffError(f"handoff of {task_id!r} is not offered to {agent}")
        now = utc_naive_now()
        sender = row.lease_holder
        # ворота §3: final, пауза любого вида, вопрос open/answered, ожидание владельца, recovery_hold
        if (refusal := await check_new_lease(s, row, now, agent=agent, via="accept",
                                             sender=sender)) is not None:
            raise HandoffError(refusal.message)
        row.lease_holder, row.lease_until = agent, now + timedelta(seconds=lease_seconds)
        row.fencing_token = (row.fencing_token or 0) + 1
        row.holder_session, row.holder_account = session, account
        row.holder_instance = identity.instance_id if identity else None
        row.holder_epoch = identity.epoch if identity else None
        row.pending_handoff_to = None
        if row.status == "open":  # blocked остаётся blocked (S6)
            row.status = "in_progress"
        clear_holder_wait(row)
        row.updated_at = now
        await record_event(s, room=room, task_id=task_id, kind="handoff_accept", agent=agent,
                           session=session, account=account, fencing_token=row.fencing_token,
                           data={"from": sender})
        await s.refresh(row)
        return task_dict(row)


async def _clear(room: str, task_id: str, agent: str, action: str,
                 fencing_token: int | None, reason: str | None,
                 instance: str | None = None) -> dict[str, Any]:
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        to = _pending(row, task_id)
        if action == "decline" and to != agent:
            raise HandoffError(f"handoff of {task_id!r} is not offered to {agent}")
        if action == "cancel":
            _require_lease(row, room, task_id, agent, fencing_token or 0,
                           await resolve_instance(s, agent, instance))
        row.pending_handoff_to = None
        row.updated_at = utc_naive_now()
        await record_event(s, room=room, task_id=task_id, kind="handoff_offer", agent=agent,
                           fencing_token=row.fencing_token, text=reason,
                           data={"action": action, "to": to})
        await s.refresh(row)
        return task_dict(row)


async def decline(*, room: str, task_id: str, agent: str,
                  reason: str | None = None) -> dict[str, Any]:
    return await _clear(room, task_id, agent, "decline", None, reason)


async def cancel(*, room: str, task_id: str, agent: str, fencing_token: int,
                 reason: str | None = None, instance: str | None = None) -> dict[str, Any]:
    return await _clear(room, task_id, agent, "cancel", fencing_token, reason, instance)
