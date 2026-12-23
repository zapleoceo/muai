"""Сразу будит облачную задачу Claude Duet, когда DOT ждёт ответа.

Наружу уходит только номер сообщения. У API запуска нет ключа идемпотентности, повтор
создал бы вторую сессию, поэтому попытка одна: пропущенное заберёт ежечасный обход.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger(__name__)

SENDER = "dot"
WAKE_STATUSES = frozenset({"request", "question", "blocked"})
FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{routine}/fire"
FIRE_HEADERS = {"anthropic-version": "2023-06-01",
                "anthropic-beta": "experimental-cc-routine-2026-04-01"}
_ROUTINE = re.compile(r"trig_[A-Za-z0-9]+")
_pending: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class WakeTarget:
    agent: str
    routine: str
    token: str = field(repr=False)


def parse_wake_target(raw: str) -> WakeTarget | None:
    if not raw.strip():
        return None
    parts = [part.strip() for part in raw.split("|")]
    if len(parts) != 3 or not all(parts) or not _ROUTINE.fullmatch(parts[1]):
        raise ValueError("DUET_WAKE_ROUTINE must be agent|trig_id|token")
    return WakeTarget(*parts)


def _target() -> WakeTarget | None:
    try:
        return parse_wake_target(os.environ.get("DUET_WAKE_ROUTINE", ""))
    except ValueError as exc:
        log.error("duet wake disabled: %s", exc)
        return None


def schedule_wake(message: dict[str, Any]) -> None:
    target = _target()
    if target is None or message.get("to") != target.agent:
        return
    if message["from"] != SENDER or message["status"] not in WAKE_STATUSES:
        return
    task = asyncio.get_running_loop().create_task(_fire(target, message["id"]), name="duet-wake")
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _fire(target: WakeTarget, message_id: int) -> None:
    text = f"DOT ждёт ответа Claude Duet в Офисе Веры. Номер сообщения: {message_id}"
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            response = await http.post(
                FIRE_URL.format(routine=target.routine), json={"text": text},
                headers={**FIRE_HEADERS, "Authorization": f"Bearer {target.token}"})
    except httpx.HTTPError as exc:
        log.warning("duet wake: outcome unknown message=%s reason=%s", message_id, type(exc).__name__)
        return
    if response.is_success:
        log.info("duet wake: started for message=%s", message_id)
    else:
        log.warning("duet wake: refused message=%s status=%s", message_id, response.status_code)
