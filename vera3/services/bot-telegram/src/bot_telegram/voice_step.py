"""Один шаг голосовой очереди: взять команду и довести её до ответа, удержания или ошибки.

Просьба о помощи остаётся за исполнителем в комнате, обычная команда идёт в память (мозг).
Старые поручения не исполняются, обрывки разбираются в фоне по одному.
Журнал — под прежним именем `bot_telegram.voice_worker`."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room.jira_only import JIRA_NOTICE
from vera_shared.telegram_send import Send
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_commands import (
    claim_command,
    fail_command,
    finish_command,
    mark_acked,
    mark_answered,
)
from vera_shared.voice_help.completeness import resolve, undecided, waited
from vera_shared.voice_help.policy import about_it_step, in_work_window
from vera_shared.voice_help.queue_state import WATCHED, hold_command
from vera_shared.voice_help.result_delivery import review_result

from bot_telegram.answer_delivery import deliver_answer
from bot_telegram.brain import BrainError, ask_brain, save_event
from bot_telegram.owner_notices import tell_owner
from bot_telegram.voice_open import open_and_notify
from bot_telegram.voice_texts import (
    NOT_DONE_TEXT,
    REPROMPT_TEXT,
    ack_text,
    say,
    stale_text,
)

log = logging.getLogger("bot_telegram.voice_worker")

#: Строки, по которым открывается срочная задача. `confirm` — от версии с
#: кнопкой «Это ты сказал?»: такие строки теперь открываются так же.
HELP_TO_OPEN = ("ready", "confirm", "opened")


#: Поручение старше этого не исполняется: «срочно напиши» через сутки после
#: звонка (шлюз лежал, ноутбук был без сети) — уже не то, о чём просили.
#: Владелец узнаёт об этом сообщением и может сказать ещё раз.
MAX_AGE = timedelta(minutes=30)


async def _resolve(row: VoiceCommandRow) -> None:
    try:
        await resolve(row, utc_naive_now())
    except Exception as e:                                  # noqa: BLE001
        # Сбой БД: строку вернёт в очередь `revive_stale`, попытки уже обнулены.
        log.warning("voice-worker: разбор обрывка %s прерван (%s)",
                    row.command_id, type(e).__name__)


async def process_one(send: Send, owner_id: int,
                      resolving: set[asyncio.Task[None]] | None = None) -> bool:
    """Claim one command; hold help for executor final, process ordinary memory normally.

    `resolving` — место фонового разбора обрывков, оно одно: пока занято, следующие обрывки
    ждут в очереди нетронутыми, а полные команды идут мимо них.
    """
    row = await claim_command(skip=undecided if resolving else None)
    if row is None:
        return False
    try:
        now = utc_naive_now()
        held = row.help_state in WATCHED
        age = now - row.spoken_at
        if row.help_state and age > MAX_AGE and not row.task_id and not waited(row):
            await tell_owner(send, row.command_id, stale_text(row, age), now)
            await review_result(row.command_id, "stale_unopened", now)
            return True
        if undecided(row):
            if resolving is None:
                await _resolve(row)
            else:
                task = asyncio.create_task(_resolve(row))
                resolving.add(task)
                task.add_done_callback(resolving.discard)
            return True
        if row.help_state and row.answered_at is not None:
            await hold_command(row.command_id, now)
            return True
        if row.answered_at is None and row.task_id is None and about_it_step(row.instruction):
            # Тема рабочая ещё до ответа: ни цитаты, ни мозга, ни карточки в общей комнате.
            await tell_owner(send, row.command_id, JIRA_NOTICE, now)
            await mark_answered(row.command_id)
            await finish_command(row.command_id)
            return True
        if (not row.help_state and row.answered_at is None and age > MAX_AGE
                and (row.acked_at is None or row.error == "BrainError HTTP 429")):
            await tell_owner(send, row.command_id, stale_text(row, age), now)
            await mark_answered(row.command_id)
        elif row.kind == "reprompt":
            if row.answered_at is None:
                await tell_owner(send, row.command_id, REPROMPT_TEXT, now)
                await mark_answered(row.command_id)
        elif row.answered_at is None:
            if row.help_state in HELP_TO_OPEN:
                held = True
                await open_and_notify(send, row, now, owner_id)
                await hold_command(row.command_id, now)
                return True
            if row.help_state:
                # Help has one final owner, including after restart/legacy intake.
                await hold_command(row.command_id, now)
                return True
            if in_work_window(row.source):
                await tell_owner(send, row.command_id, NOT_DONE_TEXT, now)
                await mark_answered(row.command_id)
                await finish_command(row.command_id)
                return True
            if row.acked_at is None:
                await say(send, ack_text(row.instruction))
                await mark_acked(row.command_id)
            answer = await ask_brain(row.instruction, owner_id, owner_id)
            msg_id = await deliver_answer(send, row, answer)
            if msg_id:
                await mark_answered(row.command_id)
                await save_event(owner_id, msg_id, "vera", answer.raw)
        if held:
            # Строку закроет help_worker, когда задачу возьмут.
            await hold_command(row.command_id, now)
        else:
            await finish_command(row.command_id)
        log.info("voice-worker: поручение %s выполнено", row.command_id)
    except Exception as e:
        status = await fail_command(row.command_id, _reason(e), row.attempts)
        log.warning("voice-worker: поручение %s не выполнено (%s), попытка %d → %s",
                    row.command_id, type(e).__name__, row.attempts, status)
    return True


def _reason(e: Exception) -> str:
    # У BrainError в тексте только HTTP-код — его оставить полезно.
    return f"BrainError {e}" if isinstance(e, BrainError) else type(e).__name__
