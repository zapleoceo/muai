"""Тексты владельцу из голосового цикла: опоздание, «Услышала», «Не смогла», отказ при окне.

Разговорная речь в журнал отсюда не попадает: модуль только собирает строки для Telegram."""
from __future__ import annotations

from datetime import timedelta
from html import escape

from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.redact import redact_secrets
from vera_shared.telegram_send import Send
from vera_shared.voice_help.policy import about_it_step, in_work_window, source_trusted

REQUEST_CHARS = 200


def _short(instruction: str) -> str:
    text = " ".join(redact_secrets(instruction).split())
    return text if len(text) <= REQUEST_CHARS else text[:REQUEST_CHARS - 1] + "…"


def _quote(instruction: str) -> str:
    """Длинная диктовка не поместится в одно уведомление Telegram."""
    return _short(instruction) if len(instruction) > 2000 else instruction


def request_line(row: VoiceCommandRow) -> str:
    """О какой просьбе речь. Пусто при рабочем окне, теме IT STEP и неподтверждённом источнике."""
    hidden = (not row.instruction or in_work_window(row.source) or about_it_step(row.instruction)
              or not source_trusted(row.confidence, row.source))
    return "" if hidden else f"\nПросьба: „{_short(row.instruction)}“."


def stale_text(row: VoiceCommandRow, age: timedelta) -> str:
    """Одно сообщение об опоздании на оба пути. При рабочем окне просьба не цитируется."""
    instruction = "" if in_work_window(row.source) or about_it_step(row.instruction) else redact_secrets(row.instruction)
    minutes = int(age.total_seconds() // 60)
    quote = f": „{_quote(instruction)}“" if instruction else ""
    return f"Поручение дошло с опозданием ({minutes} мин), не выполняю{quote}. Скажи ещё раз, если ещё нужно."


#: Команда без карточки при окне IT STEP: тема неизвестна, а в ответе мозга мог бы оказаться рабочий текст.
NOT_DONE_TEXT = "Голосовую просьбу не выполнила: открыто рабочее окно. Повтори позже или вне этого окна."


REPROMPT_TEXT = "Не расслышала поручение, повтори."


async def say(send: Send, text: str) -> None:
    """Распознанная речь в тексте: «<» в ней сломал бы HTML."""
    await send(escape(text, quote=False), text)


def ack_text(instruction: str) -> str:
    return f"Услышала: „{_quote(instruction)}“. Делаю."


def failed_text(instruction: str) -> str:
    if instruction:
        return f"Не смогла выполнить поручение: „{_short(instruction)}“."
    return "Не смогла выполнить голосовое поручение."
