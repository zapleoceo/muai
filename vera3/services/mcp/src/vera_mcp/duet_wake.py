"""Сразу будит облачную задачу Claude Duet, когда DOT ждёт ответа.

Наружу уходит только номер сообщения. Пропущенное из-за отказа заберёт ежечасный обход.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from vera_shared import duet_wake

log = logging.getLogger(__name__)

SENDER = "dot"
WAKE_STATUSES = frozenset({"request", "question", "blocked"})
_pending: set[asyncio.Task[None]] = set()


def schedule_wake(message: dict[str, Any]) -> None:
    if (message.get("from") != SENDER or message.get("status") not in WAKE_STATUSES
            or not message.get("to")):
        return
    task = asyncio.get_running_loop().create_task(
        _wake(message["to"], message["id"]), name="duet-wake")
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _wake(agent: str, message_id: int) -> None:
    setting = await duet_wake.current_setting()
    if setting is None or setting.target.agent != agent:
        return
    text = f"DOT ждёт ответа Claude Duet в Офисе Веры. Номер сообщения: {message_id}"
    try:
        status = await duet_wake.fire(setting.target, text)
    except httpx.HTTPError as exc:
        log.warning("duet wake: outcome unknown message=%s reason=%s", message_id, type(exc).__name__)
        return
    if 200 <= status < 300:
        log.info("duet wake: started for message=%s", message_id)
    else:
        log.warning("duet wake: refused message=%s status=%s", message_id, status)
