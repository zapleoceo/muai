"""Owner dashboard projection; never mutates Room, queue, dispatch or receipts."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.voice_help.policy import help_room, help_task_id
from vera_shared.voice_help.result_state import RESULT_MAX_ERRORS, parse_since

SENDING, CHECK, DELIVERED = "sending", "check", "delivered"
VOICE_STATUS_TEXT = {
    SENDING: "Результат готов. Отправляем в Telegram.",
    CHECK: "Доставка в Telegram не подтверждена. Нужна проверка.",
    DELIVERED: "Результат доставлен в Telegram.",
}
VOICE_PREPARED = "Исполнитель подготовил результат"


def voice_delivery_phase(help_state: str | None, status: str,
                         source: dict[str, Any] | None, now: datetime) -> str | None:
    """Return an owner-facing phase only; never return a receipt ID or source data."""
    source = source if isinstance(source, dict) else {}
    data = source.get("delivery")
    delivery = data if isinstance(data, dict) else {}
    reason = source.get("result_review_reason")
    if delivery.get("owner") == "brain" or reason in ("delivery_cutoff", "legacy_brain_final"):
        return None  # historical non-executor route, not a receipt for this flow

    message_id = delivery.get("message_id")
    at = delivery.get("settled_at")
    receipt_at = parse_since(at) if isinstance(at, str) else None
    current = now.astimezone(UTC).replace(tzinfo=None) if now.tzinfo is not None else now
    if (help_state == "closed" and status == "done"
            and delivery.get("owner") == "executor" and delivery.get("state") == "sent"
            and type(message_id) is int and message_id > 0
            and receipt_at is not None and receipt_at <= current):
        return DELIVERED

    errors = source.get("result_errors", 0)
    if (help_state in ("result_review", "result_unknown", "closed", "cancelled", None)
            or delivery.get("owner") not in (None, "executor")
            or delivery.get("state") == "unknown"
            or delivery.get("state") == "sent"
            or (help_state == "result_error" and (
                type(errors) is not int or errors >= RESULT_MAX_ERRORS))):
        return CHECK
    return SENDING


async def load_voice_delivery(s: AsyncSession, rows: list[RoomTaskRow],
                              now: datetime) -> dict[tuple[str, str], str]:
    """Only fetch exact Listener/Vera bindings in the authorized help room, in one query."""
    room = help_room()
    expected: dict[str, str] = {}
    for row in rows:
        if row.room != room or row.status != "done" or row.created_by != "vera":
            continue
        refs = [r.get("ref") for r in (row.refs or [])
                if isinstance(r, dict) and r.get("kind") == "voice_command"]
        if (len(refs) == 1 and isinstance(refs[0], str)
                and refs[0] and help_task_id(refs[0]) == row.task_id):
            expected[refs[0]] = row.task_id
    if not expected:
        return {}
    q = VoiceCommandRow
    matched = (await s.execute(select(q.command_id, q.task_id, q.help_state, q.status, q.source)
                               .where(q.command_id.in_(expected)))).all()
    phases: dict[tuple[str, str], str] = {}
    for command_id, task_id, help_state, status, source in matched:
        if task_id != expected[command_id]:
            continue
        phase = voice_delivery_phase(help_state, status, source, now)
        if phase is not None:
            phases[(room, task_id)] = phase
    # A verifiable voice task without its exact queue counterpart cannot have a receipt.
    found = {command_id for command_id, task_id, *_ in matched
             if task_id == expected[command_id]}
    phases.update({(room, task_id): CHECK for command_id, task_id in expected.items()
                   if command_id not in found})
    return phases
