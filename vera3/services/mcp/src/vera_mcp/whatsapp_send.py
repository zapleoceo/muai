"""Личный WhatsApp Димы: сообщение, ответ или реакция через приёмник `vera3-ingestor-whatsapp`.

Действие уходит из `room_task_outgoing` после `outbound.start`. Повтора нет: неясный ответ
становится `unknown`.
"""
from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
from vera_shared.events import whatsapp
from vera_shared.office import outbound_message
from vera_shared.office.outbound_message import SendRefused

CHANNEL = outbound_message.WHATSAPP
#: Слово вместо эмодзи снимает реакцию: пустой текст журнал не принимает.
REMOVE = "remove"
MESSAGE, REPLY, REACT = "message", "reply", "react"
_RECIPIENT = re.compile(r"(wa:[a-f0-9]{24})/(\d[-\d]*@(?:s\.whatsapp\.net|lid|g\.us))(?:/(reply|react)/([\w.-]{1,128}))?",
                        re.ASCII)
_MAX_EMOJI = 16
_READY_TIMEOUT, _SEND_TIMEOUT = 3, 90
_OUTCOMES = {"sent": outbound_message.SENT, "rejected": outbound_message.FAILED, "offline": outbound_message.FAILED}


@dataclass(frozen=True)
class Target:
    account: str
    chat_id: str
    mode: str = MESSAGE
    message_id: str | None = None


@dataclass(frozen=True)
class Result:
    """Итог для журнала, номер отправленного в WhatsApp и реакция, которая теперь стоит."""
    outcome: str
    receipt: str | None = None
    reaction: str | None = None


def target_of(recipient: str) -> Target:
    """`<account>/<chat_id>`, с `/reply/<message_id>` ответ, с `/react/<message_id>` реакция."""
    found = _RECIPIENT.fullmatch(recipient.strip())
    if not found:
        raise SendRefused("whatsapp_recipient_must_be_account_chat_and_optional_message")
    return Target(found[1], found[2], found[3] or MESSAGE, found[4])


def _emoji(text: str) -> bool:
    return len(text) <= _MAX_EMOJI and not text.isascii() and not any(c.isalnum() or c.isspace() for c in text)


async def require_known(recipient: str, text: str) -> None:
    """Чат и сообщение должны уже быть в Вере: на неизвестный адрес отправки нет."""
    target = target_of(recipient)
    if target.mode == REACT and text != REMOVE and not _emoji(text):
        raise SendRefused("whatsapp_reaction_is_one_emoji_or_remove")
    if target.message_id is None:
        if not await whatsapp.chat_known(target.account, target.chat_id):
            raise SendRefused("whatsapp_chat_unknown")
    elif await whatsapp.message(target.account, target.chat_id, target.message_id) is None:
        raise SendRefused("whatsapp_message_unknown")


async def ask(route: str, body: dict[str, Any], timeout: float = _READY_TIMEOUT) -> dict[str, Any]:
    transport = httpx.AsyncHTTPTransport(uds=os.getenv("WA_SEND_SOCKET", ""))
    async with httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False) as client:
        response = await client.post(f"http://receiver/{route}", json=body)
        response.raise_for_status()
        data = response.json()
    return data if isinstance(data, dict) else {}


async def require_ready(recipient: str) -> None:
    """Ограничить ожидание приёмника до записи `started` под блокировкой карточки."""
    try:
        async with asyncio.timeout(_READY_TIMEOUT):
            ready = bool(os.getenv("WA_SEND_SOCKET")) and (
                await ask("ready", {"account": target_of(recipient).account})).get("ready")
    except (httpx.HTTPError, OSError, ValueError):
        ready = False
    if ready is not True:
        raise SendRefused("whatsapp_not_connected_nothing_sent")


async def _body(target: Target, text: str) -> dict[str, Any] | None:
    body: dict[str, Any] = {"account": target.account, "chat": target.chat_id, "mode": target.mode,
                            "text": "" if target.mode == REACT and text == REMOVE else text}
    if target.message_id is None:
        return body
    event = await whatsapp.message(target.account, target.chat_id, target.message_id)
    if event is None:
        return None
    meta = event.metadata_ or {}
    quoted = {"text": whatsapp.body_of(event)} if target.mode == REPLY else {}
    return {**body, "target": {"id": target.message_id, "from_me": bool(meta.get("from_me")),
                               "sender": meta.get("sender_id"), **quoted}}


async def send(recipient: str, text: str) -> Result:
    """sent только по подтверждению сервера WhatsApp, failed точно не ушло, остальное unknown."""
    body = await _body(target_of(recipient), text)
    if body is None:
        return Result(outbound_message.FAILED)
    try:
        answer = await ask("send", body, _SEND_TIMEOUT)
    except httpx.ConnectError:
        return Result(outbound_message.FAILED)
    except (httpx.HTTPError, OSError, ValueError):
        return Result(outbound_message.UNKNOWN)
    return Result(_OUTCOMES.get(str(answer.get("result")), outbound_message.UNKNOWN),
                  answer.get("message_id"), answer.get("reaction"))
