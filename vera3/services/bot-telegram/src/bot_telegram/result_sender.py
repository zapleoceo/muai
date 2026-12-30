"""Итог исполнителя → владельцу: одно сообщение с квитанцией, какой бы ни вышла просьба.

Формальный изъян ответа (служебная метка, пустой ответ, не сошедшийся контракт свежести)
правит текст, а не прячет его. Не уходят секреты и результат чужой непроверенной просьбы:
вместо него владелец получает честную строку.
"""
from __future__ import annotations

import logging
from datetime import datetime
from html import escape

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.redact import redact_secrets
from vera_shared.room.jira_only import JIRA_NOTICE
from vera_shared.room.office_report import task_link
from vera_shared.room.task_number import task_number
from vera_shared.telegram_send import Send, classify_send_error
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.delivery_claim import KEY, settle
from vera_shared.voice_help.fact_route import PREFIX as FRESH_PREFIX
from vera_shared.voice_help.fact_route import external_facts, fresh_answer, fresh_result
from vera_shared.voice_help.hold import became_work, is_confirmed
from vera_shared.voice_help.owner_notice import queue_notice
from vera_shared.voice_help.policy import help_room, source_trusted
from vera_shared.voice_help.preliminary import (
    ANSWER,
    PRELIMINARY_KEY,
    clean_protocol,
    confirm_preliminary,
    confirmable,
    confirms_preliminary,
)
from vera_shared.voice_help.result_delivery import (
    REPEAT_AT,
    mark_result_unknown,
    reserve_result,
    review_result,
)
from vera_shared.voice_help.result_state import (
    RESULT_MAX_ERRORS,
    RETRY_AT,
    UNKNOWN,
    executor_result,
    record_error,
    record_receipt,
    result_errors,
    task_ending,
)
from vera_shared.voice_help.send_policy import (
    MAX_RESULT_AGE,
    REPEAT_NOTE,
    due,
    retry_delay,
)
from vera_shared.voice_help.sent_echo import remember_sent, seen_sent

from bot_telegram.formatting import TELEGRAM_MAX_CHARS
from bot_telegram.message_style import moment
from bot_telegram.office_links import numbered_message

log = logging.getLogger(__name__)
#: Место под номер карточки, ссылку и пометку повтора.
FOOTER_CHARS = 400
DONE = "✅ "
NOT_FRESH = "Свежесть данных не подтверждена."
UNTRUSTED_TEXT = ("Просьбу выполнили, но я не уверена, что её сказал ты, поэтому итог не показываю. "
                  "Он в карточке. Если просьба твоя, повтори её.")


def untrusted_text(row: VoiceCommandRow) -> str:
    """Слова просьбы не повторяются: сказать её мог не владелец. Узнать её можно по времени и карточке."""
    return f"{UNTRUSTED_TEXT}\nСказано {moment(row.spoken_at)}: {task_link(row.task_id or '', help_room())}"


def result_text(text: str, limit: int = TELEGRAM_MAX_CHARS) -> str:
    body = redact_secrets(text)
    return body if len(body) <= limit else body[:limit - 1] + "…"


async def _about(task_id: str, body: str, ending: str = "", mark: str = DONE, *,
                 authored: bool = False) -> tuple[str, str]:
    """HTML и простой текст с номером карточки. `ending` — конец строки, когда ответа `body` нет.

    Вид тот же, что у отчёта Офиса о закрытии: разбор входящих узнаёт по нему эхо своего бота."""
    async with get_session() as session:
        task = await session.get(RoomTaskRow, (help_room(), task_id))
        number = await task_number(session, help_room(), task_id)
    if not body:
        title = " ".join(redact_secrets((task.title if task else None) or "").split())
        title = title.removeprefix("Срочно: ")
        body = (f"Просьба «{title}» " if title else "Просьба ") + ending
    # Номер — первое событие карточки; у закрытой карточки событие есть всегда.
    html, plain, _ = numbered_message(mark + result_text(body, TELEGRAM_MAX_CHARS - FOOTER_CHARS),
                                      help_room(), task_id, number or 0, None, authored=authored)
    return html, plain


async def _compose(row: VoiceCommandRow) -> tuple[str, str] | None:
    """Текст итога; None — исполнитель подтвердил уже доставленный ответ, писать нечего."""
    task_id = row.task_id or ""
    found = await executor_result(help_room(), task_id)
    if found is None:
        return await _about(task_id, "", "закрыта, но ответа исполнитель не оставил. Подробности в карточке.")
    _, note, owner_result = found
    said = clean_protocol(owner_result)
    authored = bool(said)
    if confirms_preliminary(note):
        if confirmable(row.source):
            return None
        # Подтверждён ответ, который владелец мог не увидеть: показываем его самого.
        prelim = (row.source or {}).get(PRELIMINARY_KEY) or {}
        said = said or (str(prelim.get("text") or "") if prelim.get("kind") == ANSWER else "")
    # Контракт FRESH_FACTS_V1 узнаём по самому телу: шаблоны external_facts не ловят
    # всё (06.12.2026 «что сегодня на веранде» ушло владельцу сырым JSON).
    elif note.startswith(FRESH_PREFIX) or external_facts(row.instruction):
        # Карточку могли закрыть уже после начала прохода: часы свежие, а не снимок прохода.
        if (checked := fresh_result(note, utc_naive_now())) is not None:
            text = result_text(checked)
            return escape(text, quote=False), text
        said = said or fresh_answer(note) or ""
        if not said:
            return await _about(task_id, "", "не получилась: свежие данные проверить не удалось. "
                                "Подробности в карточке. Повтори просьбу, и я посмотрю заново.", mark="")
        said = f"{said} {NOT_FRESH}"
    return await _about(task_id, said, "закрыта. Подробности в карточке.", authored=authored)


async def deliver_result(send: Send, row: VoiceCommandRow, now: datetime) -> bool:
    """Результат исполнителя → владельцу. → True, если строку можно закрывать.

    Двухфазно (см. result_state): намерение пишется ДО отправки; квитанция — после.
    Уходит owner_result либо проверенный ответ FRESH_FACTS_V1, сырой note — никогда."""
    ending = await task_ending(help_room(), row.task_id or "")
    if ending is not None and ending.answered:
        # dot уже ответил сам и привязал квитанцию: второе сообщение было бы лишним.
        return await confirm_preliminary(row.command_id, row.help_state or "", now, "attested_reply")
    if ending is not None and now - ending.at > MAX_RESULT_AGE:
        await review_result(row.command_id, "delivery_expired", now)
        log.warning("help-worker: итог %s готов больше суток назад, не рассылаю", row.command_id)
        return False
    if not source_trusted(row.confidence, row.source):
        async with get_session() as session:
            task = await session.get(RoomTaskRow, (help_room(), row.task_id))
        if task is None or not is_confirmed(task.refs):
            await queue_notice(row.command_id, untrusted_text(row), now)
            await review_result(row.command_id, "source_unverified", now)
            return False
    composed = await _compose(row)
    if composed is None:
        return await confirm_preliminary(row.command_id, row.help_state or "", now)
    return await send_final(send, row, *composed, now)


async def send_final(send: Send, row: VoiceCommandRow, html: str, text: str, now: datetime) -> bool:
    """Последнее сообщение по просьбе: заявка, отправка, квитанция. → True, если доставлено.

    Карточку перечитываем уже под заявкой: рабочей она могла стать, пока готовился текст."""
    source, errors = row.source or {}, result_errors(row)
    if errors >= RESULT_MAX_ERRORS and RETRY_AT not in source:
        # Попытки исчерпала прежняя версия: задним числом такой итог не рассылается.
        await review_result(row.command_id, "delivery_expired", now)
        return False
    repeat = row.help_state == UNKNOWN
    if (repeat and not due(source.get(REPEAT_AT), now)) or (
            RETRY_AT in source and not repeat and not due(source[RETRY_AT], now)):
        return False
    held = await reserve_result(row.command_id, now)
    if held is not None:
        if held.get("owner") == "brain":
            await review_result(row.command_id, "legacy_brain_final", now)
        return False
    if repeat and (found := await seen_sent(row.command_id, (source.get(KEY) or {}).get("at"))):
        return await record_receipt(row.command_id, found, now)
    if await became_work(help_room(), row.task_id or ""):
        html = text = JIRA_NOTICE
    elif errors >= RESULT_MAX_ERRORS:
        html, text = await _about(row.task_id or "", "", "готова, но Telegram не принял текст итога. Он в карточке.")
    if repeat or source.get("result_repeated"):
        html, text = REPEAT_NOTE + html, REPEAT_NOTE + text
    await remember_sent(row.command_id, html, text, now)
    try:
        message_id = await send(html, text)
    except Exception as e:
        # send_to_owner без OWNER_TELEGRAM_ID бросает — это и есть fail-closed.
        if classify_send_error(e) == "error":
            await settle(row.command_id, "executor", "error")
            await record_error(row.command_id, errors + 1, now, now + retry_delay(e, errors + 1))
            log.warning("help-worker: результат %s не доставлен (%s), отказ %d",
                        row.command_id, type(e).__name__, errors + 1)
        else:
            await result_unknown(row.command_id, type(e).__name__, now)
        return False
    if type(message_id) is not int or message_id <= 0:
        await result_unknown(row.command_id, "no message_id", now)
        return False
    return await record_receipt(row.command_id, message_id, now)


async def result_unknown(command_id: str, why: str, now: datetime, claimed_at: str | None = None) -> None:
    """Исход отправки неизвестен: строка не закрывается, сверка и один повтор позже."""
    if await mark_result_unknown(command_id, now, claimed_at=claimed_at):
        log.warning("help-worker: результат %s: исход неизвестен (%s)", command_id, why)
