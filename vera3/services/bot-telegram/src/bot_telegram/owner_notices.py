"""Отправка коротких честных сообщений владельцу: «опоздало», «не смогла», «повтори» (`owner_notice`)."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from html import escape

from vera_shared.voice_help.chat_echo import seen_in_chat
from vera_shared.voice_help.delivery_claim import classify_send_error
from vera_shared.voice_help.owner_notice import (
    CLAIMED,
    ERROR,
    SENT,
    UNKNOWN,
    Notice,
    due_notices,
    queue_notice,
    settle_notice,
    take_notice,
)
from vera_shared.voice_help.send_policy import REPEAT_NOTE, stamp

from bot_telegram.formatting import TELEGRAM_MAX_CHARS

log = logging.getLogger(__name__)
Send = Callable[[str, str], Awaitable[int]]


async def deliver_notices(send: Send, now: datetime) -> int:
    """Отправить всё, чему пора. → сколько подтверждено. Сбой одного не держит остальные."""
    sent = 0
    for command_id, notice in await due_notices(now):
        try:
            sent += await _deliver(send, command_id, notice, now)
        except Exception as e:
            log.warning("voice-notice: %s не обработан (%s), повторю", command_id, type(e).__name__)
    return sent


async def tell_owner(send: Send, command_id: str, text: str, now: datetime) -> int:
    """Поставить сообщение и сразу отправить. Сбой отправки не мешает закрыть команду: повторит проход."""
    await queue_notice(command_id, text, now)
    return await deliver_notices(send, now)


async def _deliver(send: Send, command_id: str, seen: Notice, now: datetime) -> bool:
    blind, since = seen["state"] in (CLAIMED, UNKNOWN), stamp(seen.get("at"))
    mine = await take_notice(command_id, seen, now)
    if mine is None:
        return False
    text = str(mine["text"])
    if blind and since is not None and (found := await seen_in_chat((text, REPEAT_NOTE + text), since)):
        return await settle_notice(command_id, mine, SENT, now, message_id=found)
    if mine["repeated"]:
        text = (REPEAT_NOTE + text)[:TELEGRAM_MAX_CHARS]
    try:
        message_id = await send(escape(text, quote=False), text)
    except Exception as e:
        state = ERROR if classify_send_error(e) == "error" else UNKNOWN
        log.warning("voice-notice: %s, попытка %d: %s (%s)", command_id, mine["tries"], state, type(e).__name__)
        await settle_notice(command_id, mine, state, now, error=e)
        return False
    received = type(message_id) is int and message_id > 0
    await settle_notice(command_id, mine, SENT if received else UNKNOWN, now,
                        message_id=message_id if received else None)
    return received
