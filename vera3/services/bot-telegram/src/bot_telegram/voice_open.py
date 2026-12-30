"""Открытие срочной задачи по голосовой просьбе о помощи и предварительный ответ Веры.

Подтверждённый источник получает предварительный ответ (`preliminary`): ответ — до задачи
в комнате, уведомление о передаче — только после того, как задача появилась.
Журнал — под прежним именем `bot_telegram.voice_worker`."""
from __future__ import annotations

import logging
from datetime import datetime

from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.telegram_send import Send
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.completeness import CLARIFY, decision
from vera_shared.voice_help.policy import source_trusted
from vera_shared.voice_help.preliminary import (
    HANDOFF,
    PRELIMINARY_KEY,
    preliminary_note,
)
from vera_shared.voice_help.queue_state import mark_opened
from vera_shared.voice_help.room_intake import open_help_task

from bot_telegram import dispatch_wake
from bot_telegram.preliminary import (
    drop_preliminary,
    reserve_preliminary,
    send_preliminary,
)

log = logging.getLogger("bot_telegram.voice_worker")


def _ms(since: datetime | None, now: datetime) -> str:
    return "?" if since is None else f"{(now - since).total_seconds() * 1000:.0f}"


async def open_and_notify(send: Send, row: VoiceCommandRow, now: datetime,
                          owner_id: int = 0) -> str:
    """→ task_id. Обрывок сюда приходит уже разобранным (`completeness.resolve`).

    Подтверждённый источник: предварительный ответ Веры, затем задача на проверку.
    «Завела задачу» — наоборот, после задачи: до неё это было бы неправдой.
    Если не хватает содержания — задача с одним вопросом о нём.
    Неподтверждённый источник — только задача с пометкой и вопросом об авторстве:
    ответ мозга не запускается, ничего не исполняется. Вопрос владельцу доставляет
    `office_questions`, второго сообщения о том же отсюда нет.
    """
    source = row.source or {}
    uncertain = not source_trusted(row.confidence, source)
    verdict, instruction = decision(row), row.instruction
    question = verdict.question if verdict.kind == CLARIFY and not uncertain else ""
    prelim, notice = source.get(PRELIMINARY_KEY), False
    if not uncertain and not question and not row.task_id and (prelim is None or prelim.get("state") == "error"):
        prelim, mine = await reserve_preliminary(row.command_id, owner_id, instruction, now, source)
        notice = mine and prelim["kind"] == HANDOFF
        if mine and not notice:
            prelim = await send_preliminary(send, row.command_id, prelim)
    try:
        task_id = await open_help_task(
            command_id=row.command_id, event_id=row.event_id,
            instruction=instruction, source=row.source, uncertain=uncertain,
            reference_at=row.created_at, question=question, confidence=row.confidence,
            preliminary="" if uncertain else preliminary_note(prelim))
    except Exception:
        if notice:
            await drop_preliminary(row.command_id)
        raise
    if not uncertain and not question:
        dispatch_wake.ready.set()
    if notice:
        await send_preliminary(send, row.command_id, prelim)
    if row.help_state != "opened":
        await mark_opened(row.command_id, task_id, now)
    opened = utc_naive_now()
    log.info("voice-worker: %s очередь→задача %s мс%s",
             row.command_id, _ms(row.created_at, opened),
             " (источник не подтверждён)" if uncertain else "")
    return task_id
