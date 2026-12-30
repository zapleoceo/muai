"""Предварительный ответ Веры владельцу — сразу, одним сообщением.

Короткий справочный вопрос (`quick_route.quick_question`) — ответ мозга в быстром
режиме, до задачи; поручение с действиями, отказ мозга или сбой — «Поняла… Завела
задачу для Dot»: это уходит только после того, как задача действительно заведена.
Отправка через заявку `PRELIMINARY_KEY` (claim до отправки, квитанция после):
повтор после рестарта не шлёт второй раз, неясный исход не повторяется.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from html import escape
from typing import Any

import httpx
from vera_shared.telegram_send import Send, classify_send_error
from vera_shared.timeutil import owner_local, utc_naive_now
from vera_shared.voice_help.delivery_claim import claim, settle
from vera_shared.voice_help.policy import in_work_window
from vera_shared.voice_help.preliminary import (
    ANSWER,
    HANDOFF,
    NEUTRAL_ACK,
    PRELIMINARY_KEY,
    TEXT_CHARS,
    handoff_text,
    internal_marker,
)
from vera_shared.voice_help.quick_route import (
    quick_declined,
    quick_question,
    quick_text,
)

from bot_telegram.brain import BrainError, ask_brain

log = logging.getLogger(__name__)


async def compose_preliminary(instruction: str, owner_id: int,
                              source: dict[str, Any] | None = None) -> tuple[str, str]:
    """→ (вид, текст): ответ по сути или «завела задачу для Dot»; при окне IT STEP нейтрально."""
    if in_work_window(source):
        return HANDOFF, NEUTRAL_ACK
    phrase = quick_text(instruction).casefold().strip(" .?!")
    if re.fullmatch(r"(?:который (?:сейчас )?час|сколько (?:сейчас )?времени|какое сейчас время)", phrase):
        return ANSWER, owner_local(utc_naive_now()).strftime("Сейчас %H:%M (UTC%z).")
    if re.fullmatch(r"(?:какое (?:сегодня )?число|какая (?:сегодня )?дата|какая дата сегодня)", phrase):
        return ANSWER, owner_local(utc_naive_now()).strftime("Сегодня %d.%m.%Y (UTC%z).")
    if quick_question(instruction):
        try:
            answer = await ask_brain(quick_text(instruction), owner_id, owner_id, quick=True)
        except (BrainError, httpx.HTTPError) as e:
            log.warning("voice-worker: быстрый ответ не получен (%s)", type(e).__name__)
        else:
            if not quick_declined(answer.raw) and not internal_marker(answer.raw):
                return ANSWER, answer.raw.strip()[:TEXT_CHARS]
    return HANDOFF, handoff_text(instruction)


async def reserve_preliminary(command_id: str, owner_id: int, instruction: str, now: datetime,
                              source: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    """→ (заявка, наша ли она). Чужая/старая — как есть, её не отправляем."""
    kind, text = await compose_preliminary(instruction, owner_id, source)
    draft = {"kind": kind, "text": text}
    held = await claim(command_id, "vera", now, PRELIMINARY_KEY, draft)
    return (held, False) if held is not None else ({**draft, "state": "claimed"}, True)


async def drop_preliminary(command_id: str) -> None:
    """Задача не завелась, сообщение не отправлялось: следующая попытка возьмёт заявку снова."""
    await settle(command_id, "vera", "error", key=PRELIMINARY_KEY)


async def send_preliminary(send: Send, command_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    """Отправить свою заявку. → итоговая заявка (вид, текст, состояние, message_id)."""
    kind, text = draft["kind"], draft["text"]
    try:
        msg_id = await send(escape(text, quote=False), text)
    except Exception as exc:
        state = classify_send_error(exc)
        await settle(command_id, "vera", state, key=PRELIMINARY_KEY)
        log.warning("voice-worker: предварительный ответ %s: %s (%s), без автоповтора",
                    command_id, state, type(exc).__name__)
        return {"kind": kind, "text": text, "state": state}
    state = "sent" if type(msg_id) is int and msg_id > 0 else "unknown"
    await settle(command_id, "vera", state, msg_id if state == "sent" else None,
                 key=PRELIMINARY_KEY)
    return {"kind": kind, "text": text, "state": state,
            **({"message_id": msg_id} if state == "sent" else {})}
