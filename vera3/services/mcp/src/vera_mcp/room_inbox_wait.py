"""room_inbox_wait: исходящий длинный запрос агента вместо входящего вебхука.

Агенту не нужен публичный адрес: он сам держит запрос до `timeout_s`, сервер отвечает,
как только для него есть непрочитанное. Курсор не двигается — после обработки room_ack.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office.batch_capacity import invited
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_presence import MAX_POLL_S, PULSE_INTERVAL_S
from vera_shared.room import messages
from vera_shared.room.passport_poll import is_executor, listener_pulse, request_due

from vera_mcp import room_wake
from vera_mcp.auth import client_of
from vera_mcp.room_caller import outdate_profile
from vera_mcp.room_common import (
    MAX_BODY_CHARS,
    Agent,
    Consumer,
    Ident,
    Instance,
    Room,
    _room,
)
from vera_mcp.room_enrollment import onboarding
from vera_mcp.room_oauth import configured_agents
from vera_mcp.room_tools import room_inbox

#: Cloudflare рвёт ответ без данных на 100 с — держим запрос заметно меньше.
MAX_WAIT_S = 85
#: Подстраховка, если сигнал потерялся: спросить БД хотя бы так часто (один лёгкий запрос).
RECHECK_S = 15.0
#: Сообщение ждёт конца чужой транзакции, а её откат сигнала не шлёт.
HELD_RECHECK_S = 1.0
#: Один текст для всех: ни карточки, ни проекта, ни причины отказа в подсказке нет.
WORK_HINT = (
    "Проверь выдачу через room_task_next со своим instance и session. "
    "Начинай работу только после подтверждения аренды. При wait вернись в room_inbox_wait."
)


async def room_inbox_wait(
    ctx: Context, room: Room = "main", consumer: Consumer = messages.DEFAULT_CONSUMER,
    timeout_s: Annotated[int, Field(ge=1, le=MAX_WAIT_S)] = 80,
    after_id: Annotated[int | None, Field(ge=0)] = None,
    instance: Instance = None, session: Ident | None = None, to: Agent | None = None,
    exclude_system: bool = True, limit: Annotated[int, Field(ge=1, le=200)] = 50,
    max_body_chars: Annotated[int, Field(ge=0, le=MAX_BODY_CHARS)] = 0,
    pool: bool = False,
    poll_interval_s: Annotated[int | None, Field(ge=0, le=MAX_POLL_S)] = None,
) -> dict[str, Any]:
    """Как room_inbox, но ждёт до timeout_s (≤85), пока не появится непрочитанное; timed_out=true — ничего не пришло. after_id задаёт точку отсчёта вместо курсора. Курсор не двигает: после обработки room_ack. Если next_step=room_task_next, проверь выдачу со своим instance и session. Подсказка не даёт аренду. pool=true — сессия готова брать задачи общего пула, нужны instance и session; проверяющие и субагенты его не передают. poll_interval_s — через сколько секунд сессия вернётся сюда, если не держит ожидание постоянно (например 600 при обходе раз в 10 минут, не больше 1800); если карточку больше некому отдать, диспетчер ждёт приёма до этого возврата. Long-poll for unread messages."""
    actor, name = client_of(ctx), _room(room)
    required = (await onboarding(actor, instance)).get("required")
    bound = bool(instance and session and not required)
    listens = bound and to in (None, actor)

    async def pulse(*, delivered: bool) -> None:
        # The client may start a long turn after an answer, so the dispatcher must know that it was read.
        if listens and instance and session:
            await listener_pulse(actor, instance, room, session, pool=pool,
                                 poll_s=poll_interval_s, delivered=delivered)

    async def work(news: datetime | None = None) -> bool:
        return bool(bound and instance and session
                    and await _work_available(actor, room, to, instance, session, news))

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    pulse_due = loop.time()
    labels: set[str] | None = None
    tried: datetime | None = None
    passport: dict[str, Any] = {}
    with room_wake.waiting(name, actor, session) as waiter:
        while True:
            await room_wake.ensure_listener()
            # Сигнал снят до чтения: сообщение, пришедшее после него, разбудит снова.
            everything = waiter.take()
            if labels is None:
                labels = await messages.own_labels(agent=actor, room=name, reserved=configured_agents())
            unread = await messages.first_unread(
                agent=actor, room=name, consumer=consumer, labels=labels, after_id=after_id, to=to,
                exclude_system=exclude_system, session=session)
            held = unread is not None and await messages.held_back(name, unread)
            ready = unread is not None and not held
            beat = loop.time() >= pulse_due
            if beat or everything:
                passport = passport or await request_due(actor, instance)
            if beat:
                if not ready:
                    await pulse(delivered=False)
                pulse_due = loop.time() + PULSE_INTERVAL_S
            offered = False
            news = room_wake.version(session)
            if not ready and not passport and news and news != tried:
                tried, offered = news, await work(news)
            remaining = deadline - loop.time()
            if ready or passport or offered or remaining <= 0:
                # request_due выдаёт запрос один раз, поэтому ответ несёт тот, что получен здесь.
                result = {**await room_inbox(
                    ctx, room=room, consumer=consumer, limit=limit, after_id=after_id, session=session,
                    to=to, instance=instance, exclude_system=exclude_system,
                    max_body_chars=max_body_chars), **passport}
                found = bool(result["messages"])
                if found:
                    await pulse(delivered=True)
                answered = bool(found or result.get("passport_request"))
                # Поток сообщений не должен заслонять свободную работу: ответ с ними не доживает до таймаута.
                if offered or ((found or (not answered and remaining <= 0)) and await work()):
                    result.update(next_step="room_task_next", work_hint=invited(WORK_HINT))
                    answered = True
                if answered or remaining <= 0:
                    return {**result, "timed_out": not answered}
            pause = min(remaining, HELD_RECHECK_S if held else RECHECK_S, pulse_due - loop.time())
            woken = await room_wake.wait_since(waiter, pause)
            outdate_profile()
            if not woken:
                labels = None
                room_wake.scan_cards(max_age_s=RECHECK_S)


async def _work_available(actor: str, room: str, to: str | None, instance: str, session: str,
                          news: datetime | None) -> bool:
    if room != office_room() or to not in (None, actor) or not is_executor(actor):
        return False
    from vera_shared.room.visit import idle_hint

    return await idle_hint(room, actor, instance, session, news=news)


WAIT_TOOLS = (room_inbox_wait,)
