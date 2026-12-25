"""Короткое честное сообщение владельцу по команде: одно на команду, до доставки.

Хранится ключом `KEY` в `voice_command_queue.source`, без миграции:

    due ─▶ claimed ─▶ sent
               ├─ точный отказ ─▶ error (повтор с паузой, не дольше MAX_RESULT_AGE)
               └─ исход неясен ─▶ unknown (один повтор с пометкой) ─▶ sent | lost

У строк, закрытых до появления этого ключа, его нет: старое молчание не рассылается.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.voice_help.delivery_claim import _swap
from vera_shared.voice_help.send_policy import (
    CLAIM_TIMEOUT,
    MAX_RESULT_AGE,
    REPEAT_AFTER,
    due,
    retry_delay,
    stamp,
)

KEY = "owner_notice"
DUE, CLAIMED, SENT, ERROR, UNKNOWN, LOST = "due", "claimed", "sent", "error", "unknown", "lost"
Notice = dict[str, Any]


async def queue_notice(command_id: str, text: str, now: datetime, *, sent_at: str | None = None) -> bool:
    """→ поставлено ли сейчас. `sent_at` — текст уже уходил тогда, исход неизвестен: остался повтор."""
    def put(current: Notice | None) -> Notice | None:
        if current is not None:
            return None
        notice: Notice = {"text": text, "state": DUE, "queued_at": now.isoformat(),
                          "at": now.isoformat(), "tries": 0}
        if sent_at is not None:
            notice |= {"state": UNKNOWN, "at": sent_at, "next_at": (now + REPEAT_AFTER).isoformat()}
        return notice

    return await _swap(command_id, put, KEY) is not None


def _ready(notice: Notice, now: datetime) -> bool:
    state = notice.get("state")
    if state == DUE:
        return True
    if state == CLAIMED:
        at = stamp(notice.get("at"))
        return at is None or now - at >= CLAIM_TIMEOUT
    return due(notice.get("next_at"), now)


async def due_notices(now: datetime) -> list[tuple[str, Notice]]:
    state = VoiceCommandRow.source[(KEY, "state")].as_string()
    async with get_session() as s:
        rows = (await s.execute(
            select(VoiceCommandRow.command_id, VoiceCommandRow.source)
            .where(state.in_((DUE, CLAIMED, ERROR, UNKNOWN)))
            .order_by(VoiceCommandRow.created_at))).all()
    found = [(command_id, dict(source[KEY])) for command_id, source in rows]
    return [(command_id, notice) for command_id, notice in found if _ready(notice, now)]


async def take_notice(command_id: str, seen: Notice, now: datetime) -> Notice | None:
    """Заявка до отправки. None — взял другой процесс либо единственный повтор уже был."""
    blind = seen["state"] in (CLAIMED, UNKNOWN)
    queued = stamp(seen.get("queued_at"))
    over = (blind and seen.get("repeated")) or (queued is not None and now - queued > MAX_RESULT_AGE)

    def take(current: Notice | None) -> Notice | None:
        if current != seen:
            return None
        if over:
            return _closed(seen, LOST)
        return {**seen, "state": CLAIMED, "at": now.isoformat(), "tries": seen.get("tries", 0) + 1,
                "repeated": bool(seen.get("repeated") or blind)}

    taken = await _swap(command_id, take, KEY)
    return taken if taken is not None and taken["state"] == CLAIMED else None


def _closed(notice: Notice, state: str, **extra: Any) -> Notice:
    """Текст цитирует просьбу: после исхода он в очереди не нужен."""
    return {k: v for k, v in notice.items() if k not in ("text", "next_at")} | {"state": state, **extra}


async def settle_notice(command_id: str, mine: Notice, state: str, now: datetime, *,
                        message_id: int | None = None, error: BaseException | None = None) -> bool:
    def put(current: Notice | None) -> Notice | None:
        if current != mine:
            return None
        if state == SENT:
            return _closed(mine, SENT, message_id=message_id)
        if state == ERROR:
            return {**mine, "state": ERROR,
                    "next_at": (now + retry_delay(error, mine.get("tries", 1))).isoformat()}
        if mine.get("repeated"):
            return _closed(mine, LOST)
        return {**mine, "state": UNKNOWN, "next_at": (now + REPEAT_AFTER).isoformat()}

    return await _swap(command_id, put, KEY) is not None
