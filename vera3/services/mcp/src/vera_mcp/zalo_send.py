"""Личный Zalo Димы: одно текстовое сообщение через приёмник `vera3-ingestor-zalo`.

Сообщение уходит из `room_task_outgoing` после `outbound.start`. Повтора нет: неясный ответ
становится `unknown`.
"""
from __future__ import annotations

import asyncio
import os
import re

import httpx
from vera_shared.office import outbound_message
from vera_shared.office.outbound_message import SendRefused

CHANNEL = "zalo"
_RECIPIENT = re.compile(r"(user|group):(\d{1,30})")
_READY_TIMEOUT, _SEND_TIMEOUT = 3, 60
_OUTCOMES = {"sent": outbound_message.SENT, "rejected": outbound_message.FAILED, "offline": outbound_message.FAILED}


def recipient_of(value: str) -> tuple[str, str]:
    """`user:<id>` или `group:<id>`: у события Zalo это `sender_id` или `chat_id` группы."""
    found = _RECIPIENT.fullmatch(value.strip())
    if not found:
        raise SendRefused("zalo_recipient_must_be_user_or_group_id")
    return found[1], found[2]


async def _ask(route: str, body: dict[str, str], timeout: float) -> dict:
    socket = os.getenv("ZALO_SEND_SOCKET", "")
    async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket), timeout=timeout,
                                 trust_env=False) as client:
        response = await client.post(f"http://receiver/{route}", json=body)
        response.raise_for_status()
        data = response.json()
    return data if isinstance(data, dict) else {}


async def require_ready() -> None:
    """Ограничить ожидание приёмника до записи `started` под блокировкой карточки."""
    try:
        async with asyncio.timeout(_READY_TIMEOUT):
            ready = bool(os.getenv("ZALO_SEND_SOCKET")) and (
                await _ask("ready", {}, _READY_TIMEOUT)).get("ready")
    except (httpx.HTTPError, OSError, ValueError):
        ready = False
    if ready is not True:
        raise SendRefused("zalo_not_connected_nothing_sent")


async def send(recipient: str, text: str) -> str:
    """Итог для журнала: sent, failed (точно не ушло) или unknown."""
    kind, ident = recipient_of(recipient)
    try:
        answer = await _ask("send", {"kind": kind, "id": ident, "text": text}, _SEND_TIMEOUT)
    except httpx.ConnectError:
        return outbound_message.FAILED
    except (httpx.HTTPError, OSError, ValueError):
        return outbound_message.UNKNOWN
    return _OUTCOMES.get(str(answer.get("result")), outbound_message.UNKNOWN)


async def receiver_status() -> dict:
    """Без QR и секретов: связь и счётчики доставки серверного приёмника."""
    if not os.getenv("ZALO_SEND_SOCKET"):
        return {"ok": False, "state": "unavailable"}
    try:
        answer = await _ask("status", {}, _READY_TIMEOUT)
    except (httpx.HTTPError, OSError, ValueError):
        return {"ok": False, "state": "unavailable"}
    allowed = ("state", "linked", "pending", "delivered", "rejected", "latest", "delivery_error", "retry_at")
    if not isinstance(answer.get("state"), str) or not isinstance(answer.get("linked"), bool):
        return {"ok": False, "state": "unavailable"}
    return {"ok": True, **{key: answer[key] for key in allowed if key in answer}}
