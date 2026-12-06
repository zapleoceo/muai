"""Owner dashboard projection; never mutates Room, queue, dispatch or receipts."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.voice_commands import GUARD_VERSION
from vera_shared.voice_help.policy import (
    AGENT,
    SOURCE_ATTESTED,
    SOURCE_CONFIRMED,
    help_room,
    help_task_id,
    source_uncertain,
)
from vera_shared.voice_help.preliminary import CONFIRMED_OUTCOME, confirmable
from vera_shared.voice_help.result_state import RESULT_MAX_ERRORS, parse_since

SENDING, CHECK, DELIVERED = "sending", "check", "delivered"
VOICE_STATUS_TEXT = {
    SENDING: "Результат готов. Отправляем в Telegram.",
    CHECK: "Доставка в Telegram не подтверждена. Нужна проверка.",
    DELIVERED: "Результат доставлен в Telegram.",
}
VOICE_PREPARED = "Исполнитель подготовил результат"


def voice_delivery_phase(help_state: str | None, status: str,
                         source: dict[str, Any] | None, now: datetime, *,
                         verified_source: bool) -> str | None:
    """Return an owner-facing phase only; never return a receipt ID or source data."""
    source = source if isinstance(source, dict) else {}
    data = source.get("delivery")
    delivery = data if isinstance(data, dict) else {}
    reason = source.get("result_review_reason")
    if delivery.get("owner") == "brain" or reason in ("delivery_cutoff", "legacy_brain_final"):
        return None  # historical non-executor route, not a receipt for this flow
    if not verified_source:
        return CHECK

    message_id = delivery.get("message_id")
    at = delivery.get("settled_at")
    receipt_at = parse_since(at) if isinstance(at, str) else None
    current = now.astimezone(UTC).replace(tzinfo=None) if now.tzinfo is not None else now
    if (help_state == "closed" and status == "done"
            and delivery.get("owner") == "executor" and delivery.get("state") == "sent"
            and type(message_id) is int and message_id > 0
            and receipt_at is not None and receipt_at <= current):
        return DELIVERED
    if (help_state == "closed" and status == "done"
            and source.get("execution_outcome") == CONFIRMED_OUTCOME and confirmable(source)):
        return DELIVERED  # исполнитель подтвердил уже доставленный ответ Веры

    errors = source.get("result_errors", 0)
    if (help_state in ("result_review", "result_unknown", "closed", "cancelled", None)
            or delivery.get("owner") not in (None, "executor")
            or delivery.get("state") == "unknown"
            or delivery.get("state") == "sent"
            or (help_state == "result_error" and (
                type(errors) is not int or errors >= RESULT_MAX_ERRORS))):
        return CHECK
    return SENDING


def _listener_verified(confidence: float | None, source: dict[str, Any] | None) -> bool:
    source = source if isinstance(source, dict) else {}
    return (source.get("guard_version") == GUARD_VERSION and source.get("guard") == "own"
            and not source_uncertain(confidence, source.get("doubts") or []))


def _marked(row: RoomTaskRow, mark: str) -> bool:
    return any(isinstance(r, dict) and r.get("kind") == "source" and r.get("ref") == mark
               for r in row.refs or [])


async def _source_authority(s: AsyncSession, room: str, known: list[RoomTaskRow]
                            ) -> tuple[set[str], set[str]]:
    """Corroborate editable refs with server events; attested completions use their own receipt."""
    manual = {r.task_id for r in known if _marked(r, SOURCE_CONFIRMED)}
    attested = {r.task_id for r in known if _marked(r, SOURCE_ATTESTED)}
    if not manual and not attested:
        return set(), set()
    event = RoomTaskEventRow
    events = (await s.execute(select(event.id, event.task_id, event.kind, event.agent, event.data)
                              .where(event.room == room, event.task_id.in_(manual | attested),
                                     event.kind.in_(("progress", "delegated_attestation", "done")))
                              .order_by(event.id))).all()
    records = [(ident, task, kind, agent, data if isinstance(data, dict) else {})
               for ident, task, kind, agent, data in events]
    confirmed = {task for _, task, kind, agent, data in records
                 if task in manual and kind == "progress" and agent == AGENT
                 and data.get("ref") == SOURCE_CONFIRMED}
    attest_ids = {(task, event_id) for event_id, task, kind, agent, _ in records
                  if task in attested and kind == "delegated_attestation" and agent == "dot"}
    final_events = {task: (agent, data) for _, task, kind, agent, data in records if kind == "done"}
    receipt_tasks = {task for task, (agent, data) in final_events.items()
                     if task in attested and agent == "dot"
                     and type(data.get("attestation_event_id")) is int
                     and (task, data["attestation_event_id"]) in attest_ids
                     and isinstance(data.get("receipt_id"), str) and data["receipt_id"].strip()}
    return confirmed, receipt_tasks


async def load_voice_delivery(s: AsyncSession, rows: list[RoomTaskRow],
                              now: datetime) -> dict[tuple[str, str], str]:
    """Only fetch exact Listener/Vera bindings in the authorized help room."""
    room = help_room()
    expected: dict[str, RoomTaskRow] = {}
    for row in rows:
        if row.room != room or row.status != "done" or row.created_by != AGENT:
            continue
        refs = [r.get("ref") for r in (row.refs or [])
                if isinstance(r, dict) and r.get("kind") == "voice_command"]
        if (len(refs) == 1 and isinstance(refs[0], str)
                and refs[0] and help_task_id(refs[0]) == row.task_id):
            expected[refs[0]] = row
    if not expected:
        return {}
    q = VoiceCommandRow
    matched = (await s.execute(select(q.command_id, q.task_id, q.help_state, q.status,
                                      q.source, q.confidence)
                               .where(q.command_id.in_(expected)))).all()
    bound = [(expected[cid], state, status, source, _listener_verified(confidence, source))
             for cid, tid, state, status, source, confidence in matched
             if tid == expected[cid].task_id]
    confirmed, already_completed = await _source_authority(s, room, list(expected.values()))
    phases = {(room, r.task_id): CHECK for r in expected.values()
              if r.task_id not in already_completed}
    for row, state, status, source, verified in bound:
        key = (room, row.task_id)
        if row.task_id in already_completed:
            continue  # established attested completion is not an executor Telegram result
        phase = voice_delivery_phase(state, status, source, now,
                                     verified_source=verified or row.task_id in confirmed)
        if phase is None:
            phases.pop(key, None)
        else:
            phases[key] = phase
    return phases
