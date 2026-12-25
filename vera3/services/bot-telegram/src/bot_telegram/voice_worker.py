"""Voice intake: help belongs to the existing Room executor; non-help uses memory.

A verified help command gets Vera's own preliminary message (`preliminary`, within
seconds): an answer before the Room task, a handoff notice only after the task exists.
The executor reviews and may supplement, seeing what the owner already received.

Short honest endings («опоздало», «не смогла») go through `owner_notices`, one per command.
Uncertain sources remain on the existing owner-confirmation hold. No historic
command is replayed and no Room ACK/offer is treated as acceptance."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from html import escape

from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.redact import redact_secrets
from vera_shared.room.jira_only import JIRA_NOTICE, JiraOnly
from vera_shared.room.office_report import task_link
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_commands import (
    claim_command,
    fail_command,
    finish_command,
    get_command,
    mark_acked,
    mark_answered,
    mark_notified,
    pending_notifications,
    revive_stale,
)
from vera_shared.voice_help.completeness import (
    CLARIFY,
    decision,
    resolve,
    undecided,
    waited,
)
from vera_shared.voice_help.hold import became_work
from vera_shared.voice_help.owner_notice import queue_notice
from vera_shared.voice_help.policy import (
    about_it_step,
    help_room,
    in_work_window,
    source_trusted,
)
from vera_shared.voice_help.preliminary import (
    HANDOFF,
    PRELIMINARY_KEY,
    preliminary_note,
)
from vera_shared.voice_help.queue_state import (
    WATCHED,
    hold_command,
    mark_escalated,
    mark_opened,
)
from vera_shared.voice_help.result_delivery import review_result
from vera_shared.voice_help.room_intake import escalate, open_help_task
from vera_shared.voice_help.send_policy import MAX_RESULT_AGE

from bot_telegram.answer_delivery import deliver_answer
from bot_telegram.brain import BrainError, ask_brain, save_event
from bot_telegram.help_worker import (
    ESCALATING,
    FAILED,
    failure_route,
    track_help,
)
from bot_telegram.owner_notices import deliver_notices, tell_owner
from bot_telegram.preliminary import (
    drop_preliminary,
    reserve_preliminary,
    send_preliminary,
)

log = logging.getLogger(__name__)

POLL_S = 2.0
#: Зависшие ищем реже: порог зависания десять минут, минута к нему ничего не меняет.
REVIVE_EVERY_S = 60.0
#: `Send(html, plain)` → id отправленного сообщения. plain — запасной текст на
#: случай, если Telegram отклонит HTML (см. formatting.plain_fallback).
Send = Callable[[str, str], Awaitable[int]]

#: Строки, по которым открывается срочная задача. `confirm` — от версии с
#: кнопкой «Это ты сказал?»: такие строки теперь открываются так же.
HELP_TO_OPEN = ("ready", "confirm", "opened")


#: Поручение старше этого не исполняется: «срочно напиши» через сутки после
#: звонка (шлюз лежал, ноутбук был без сети) — уже не то, о чём просили.
#: Владелец узнаёт об этом сообщением и может сказать ещё раз.
MAX_AGE = timedelta(minutes=30)


def stale_text(row: VoiceCommandRow, age: timedelta) -> str:
    """Одно сообщение об опоздании на оба пути. При рабочем окне просьба не цитируется."""
    instruction = "" if in_work_window(row.source) or about_it_step(row.instruction) else redact_secrets(row.instruction)
    minutes = int(age.total_seconds() // 60)
    quote = f": „{instruction}“" if instruction else ""
    return f"Поручение дошло с опозданием ({minutes} мин), не выполняю{quote}. Скажи ещё раз, если ещё нужно."


#: Команда без карточки при окне IT STEP: тема неизвестна, а в ответе мозга мог бы оказаться рабочий текст.
NOT_DONE_TEXT = "Голосовую просьбу не выполнила: открыто рабочее окно. Повтори позже или вне этого окна."


REPROMPT_TEXT = "Не расслышала поручение, повтори."


async def say(send: Send, text: str) -> None:
    """Распознанная речь в тексте: «<» в ней сломал бы HTML."""
    await send(escape(text, quote=False), text)


def ack_text(instruction: str) -> str:
    return f"Услышала: „{instruction}“. Делаю."


def failed_text(instruction: str) -> str:
    if instruction:
        instruction = " ".join(redact_secrets(instruction).split())
        if len(instruction) > 200:
            instruction = instruction[:199] + "…"
        return f"Не смогла выполнить поручение: „{instruction}“."
    return "Не смогла выполнить голосовое поручение."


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
    if notice:
        await send_preliminary(send, row.command_id, prelim)
    if row.help_state != "opened":
        await mark_opened(row.command_id, task_id, now)
    opened = utc_naive_now()
    log.info("voice-worker: %s очередь→задача %s мс%s",
             row.command_id, _ms(row.created_at, opened),
             " (источник не подтверждён)" if uncertain else "")
    return task_id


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
        if not row.help_state and row.answered_at is None and row.acked_at is None and age > MAX_AGE:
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


async def notify_failed(send: Send) -> int:
    """Сообщить владельцу о поручениях, выполнить которые не вышло. → сколько.

    Сообщение сначала записывается (`owner_notice`), потом команда отмечается: сбой отправки
    повторит `deliver_notices` с паузой, а не этот проход каждые две секунды.
    """
    now = utc_naive_now()
    for command_id, instruction, answered in await pending_notifications():
        if answered:
            # Ответ уже ушёл, а упало что-то после (запись события, finish).
            # «Не смогла» поверх полученного ответа — ложь владельцу.
            await mark_notified(command_id)
            continue
        row = await get_command(command_id)
        if row and row.task_id and await became_work(help_room(), row.task_id):
            await mark_notified(command_id)  # `track_help` скажет одну нейтральную строку
            continue
        if row and row.help_state is not None:
            route, _ = await failure_route(row)
            if route != FAILED:
                # A live task or an executor result supersedes the failed preliminary answer.
                if route == ESCALATING and row.help_state == "opened":
                    await escalate(task_id=row.task_id)
                    await mark_escalated(command_id, utc_naive_now())
                await mark_notified(command_id)
                continue
        if row and now - row.created_at > MAX_RESULT_AGE:
            await mark_notified(command_id)  # застряло у прежней версии: сутки спустя это уже не новость
            continue
        # Цитата и ссылка на карточку только там, где ничто не говорит о работе. Нет строки — тема неизвестна.
        work = about_it_step(instruction) or row is not None and row.error == JiraOnly.__name__  # см. `_reason`
        quoted = not work and row is not None and not in_work_window(row.source)
        text = JIRA_NOTICE if work else failed_text(instruction if quoted else "")
        if quoted and row.task_id:
            text += "\n" + task_link(row.task_id, help_room())
        await queue_notice(command_id, text, now)
        await mark_notified(command_id)
    return await deliver_notices(send, now)


async def run_forever(send: Send, owner_id: int) -> None:
    if owner_id == 0:
        # Fail-closed, как `_owner_only` в боте: без адресата поручения ждут
        # в очереди, а не уходят кому попало.
        log.error("voice-worker: OWNER_TELEGRAM_ID не задан — поручения не исполняю")
        return
    log.info("voice-worker: запущен")
    resolving: set[asyncio.Task[None]] = set()
    revive_at = 0.0
    while True:
        try:
            if time.monotonic() >= revive_at:
                await revive_stale()
                revive_at = time.monotonic() + REVIVE_EVERY_S
            await notify_failed(send)
            await track_help(send, utc_naive_now())
            await deliver_notices(send, utc_naive_now())
            busy = await process_one(send, owner_id, resolving)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Сбой БД или Telegram не имеет права убить воркер: очередь встала бы молча.
            log.exception("voice-worker: цикл упал")
            busy = False
        if not busy:
            await asyncio.sleep(POLL_S)
