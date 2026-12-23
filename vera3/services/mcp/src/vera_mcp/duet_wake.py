"""Будит облачную задачу Claude Duet, когда DOT ждёт ответа: HTTP-запуск вместо опроса.

Наружу уходят только номера сообщений. У API запуска нет ключа идемпотентности, повтор
создал бы вторую сессию, поэтому попытка одна: пропущенное заберёт ежечасный обход.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

import httpx
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.room import messages

log = logging.getLogger(__name__)

SENDER = "dot"
WAKE_STATUSES = frozenset({"request", "question", "blocked"})
GRACE_S = 120.0
COOLDOWN_S = 600.0
FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{routine}/fire"
FIRE_HEADERS = {"anthropic-version": "2023-06-01",
                "anthropic-beta": "experimental-cc-routine-2026-04-01"}
_ROUTINE = re.compile(r"trig_[A-Za-z0-9]+")


@dataclass(frozen=True)
class WakeTarget:
    agent: str
    routine: str
    token: str = field(repr=False)


_waiting: list[dict[str, Any]] = []
_task: asyncio.Task[None] | None = None
_last_fire: float | None = None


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
    global _task
    if message["from"] != SENDER or message["status"] not in WAKE_STATUSES:
        return
    target = _target()
    if target is None or message["to"] != target.agent:
        return
    _waiting.append(message)
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_drain(target), name="duet-wake")


def _delay() -> float:
    if _last_fire is None:
        return GRACE_S
    return max(GRACE_S, _last_fire + COOLDOWN_S - monotonic())


async def _drain(target: WakeTarget) -> None:
    global _last_fire
    while _waiting:
        await asyncio.sleep(_delay())
        batch = _waiting[:]
        _waiting.clear()
        try:
            unanswered = [m["id"] for m in batch if not await messages.has_reply(
                room=m["room"], in_reply_to=m["message_id"], from_agent=target.agent)]
        except (SQLAlchemyError, OSError) as exc:
            log.warning("duet wake: reply check failed: %s", type(exc).__name__)
            continue
        if unanswered:
            _last_fire = monotonic()
            await _fire(target, unanswered)


async def _fire(target: WakeTarget, ids: list[int]) -> None:
    text = ("DOT ждёт ответа Claude Duet в Офисе Веры. Номера сообщений: "
            + ", ".join(map(str, ids)))
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            response = await http.post(
                FIRE_URL.format(routine=target.routine), json={"text": text},
                headers={**FIRE_HEADERS, "Authorization": f"Bearer {target.token}"})
    except httpx.HTTPError as exc:
        log.warning("duet wake: outcome unknown messages=%s reason=%s", ids, type(exc).__name__)
        return
    if response.is_success:
        log.info("duet wake: started for messages=%s", ids)
    else:
        log.warning("duet wake: refused messages=%s status=%s", ids, response.status_code)
