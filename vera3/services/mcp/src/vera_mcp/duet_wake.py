"""Сразу будит облачную задачу Claude Duet: DOT ждёт ответа, Вера передала ей голосовой вопрос или Офис
просит решить вопрос исполнителя.

Наружу уходит только номер сообщения. Отказ побудки ничего не задерживает: вопрос исполнителя уходит
владельцу по общему сроку, остальное Duet увидит, когда придёт сама.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import String, cast, exists, select
from sqlalchemy.exc import IntegrityError
from vera_shared import duet_wake
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Msg
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.policy import (
    AGENT,
    VOICE_FALLBACK_TO,
    help_room,
    voice_dispatch_id,
)

log = logging.getLogger(__name__)

SENDER = "dot"
WAKE_STATUSES = frozenset({"request", "question", "blocked"})
# The mark in console_studio_items: the one call for this request was made. It is written before the call, so it
# proves neither that Duet started nor that she got the question. Only her receipt in the room proves that.
VOICE_WAKE = "voice_wake"
VOICE_WINDOW = timedelta(hours=1)  # an older request was already seen by the hourly round
# The same mark for a question of an executor that Office asks Duet to settle.
QUESTION_WAKE = "question_wake"
# After the first request and its repeat the owner gets the question himself: an older request is his already.
QUESTION_WINDOW = 2 * pm_engine.PRIVATE_WINDOW
_pending: set[asyncio.Task[None]] = set()


def schedule_wake(message: dict[str, Any]) -> None:
    if (message.get("from") != SENDER or message.get("status") not in WAKE_STATUSES
            or not message.get("to")):
        return
    _start(message["to"], message["id"], "DOT ждёт ответа Claude Duet в Офисе Веры.")


async def wake_for_voice() -> None:
    """Voice questions passed to Duet. The dispatcher has no key of the wake-up, so this service looks for them.

    The mark is written before the call: one request calls once, also with several processes or a restart.
    A paused routine refuses the call, then Duet finds the question on her hourly round."""
    async with get_session() as s:
        waiting = list(await s.scalars(select(Msg.id).join(
            Task, (Task.room == Msg.room) & (Task.task_id == Msg.task_id)).where(
                Msg.room == help_room(), Msg.created_at > utc_naive_now() - VOICE_WINDOW,
                Msg.from_agent == AGENT, Msg.to_agent == VOICE_FALLBACK_TO, Msg.status == "request",
                Msg.message_id == voice_dispatch_id("") + Task.task_id + f"-{VOICE_FALLBACK_TO}",
                Task.lease_holder == AGENT,
                ~exists().where(Item.kind == VOICE_WAKE, Item.id == cast(Msg.id, String)))))
    await _call_once(VOICE_WAKE, waiting, "Вера передала Claude Duet срочный голосовой вопрос владельца.")


async def wake_for_question() -> None:
    """Questions of executors that Office asks Duet to settle before the owner. She makes no rounds of her own,
    so without this call she never sees the request.

    Only the first request of an open question calls, once. The deadline of the owner does not depend on it:
    with no setting, a paused routine or a network error the question goes to him at the same time."""
    async with get_session() as s:
        waiting = list(await s.scalars(select(Msg.id).join(
            Question, pm_engine.first_request(Msg, VOICE_FALLBACK_TO)).where(
                Msg.created_at > utc_naive_now() - QUESTION_WINDOW, Msg.to_agent == VOICE_FALLBACK_TO,
                Question.status == "open",
                ~exists().where(Item.kind == QUESTION_WAKE, Item.id == cast(Msg.id, String)))))
    await _call_once(QUESTION_WAKE, waiting,
                     "Офис просит Claude Duet решить вопрос исполнителя, пока он не ушёл владельцу.")


async def _call_once(kind: str, waiting: list[int], reason: str) -> None:
    if not waiting or await duet_wake.current_setting() is None:
        return
    for message_id in waiting:
        try:
            async with get_session() as s:
                s.add(Item(kind=kind, id=str(message_id), body={"at": utc_naive_now().isoformat()}))
        except IntegrityError:
            continue
        _start(VOICE_FALLBACK_TO, message_id, reason)


def _start(agent: str, message_id: int, reason: str) -> None:
    task = asyncio.get_running_loop().create_task(_wake(agent, message_id, reason), name="duet-wake")
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _wake(agent: str, message_id: int, reason: str) -> None:
    setting = await duet_wake.current_setting()
    if setting is None or setting.target.agent != agent:
        return
    text = f"{reason} Номер сообщения: {message_id}"
    try:
        status = await duet_wake.fire(setting.target, text)
    except httpx.HTTPError as exc:
        log.warning("duet wake: outcome unknown message=%s reason=%s", message_id, type(exc).__name__)
        return
    if 200 <= status < 300:
        log.info("duet wake: started for message=%s", message_id)
    else:
        log.warning("duet wake: refused message=%s status=%s", message_id, status)
