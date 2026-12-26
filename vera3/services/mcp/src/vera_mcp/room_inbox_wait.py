"""room_inbox_wait: исходящий длинный запрос агента вместо входящего вебхука.

Агенту не нужен публичный адрес: он сам держит запрос до `timeout_s`, сервер отвечает,
как только для него есть непрочитанное. Курсор не двигается — после обработки room_ack.
"""
from __future__ import annotations

import asyncio
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office.batch_capacity import invited
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_presence import MAX_POLL_S, PULSE_INTERVAL_S
from vera_shared.room import messages
from vera_shared.room.passport_poll import is_executor, listener_pulse

from vera_mcp import room_wake
from vera_mcp.auth import client_of
from vera_mcp.room_common import MAX_BODY_CHARS, Agent, Consumer, Ident, Instance, Room
from vera_mcp.room_tools import room_inbox

#: Cloudflare рвёт ответ без данных на 100 с — держим запрос заметно меньше.
MAX_WAIT_S = 85
#: Подстраховка, если LISTEN-соединение молча умерло: перечитать БД хотя бы так часто.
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
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    pulse_due = loop.time()
    while True:
        seen = room_wake.version()
        recheck_s = HELD_RECHECK_S if await messages.held_back(room) else RECHECK_S
        result = await room_inbox(ctx, room=room, consumer=consumer, limit=limit,
                                  after_id=after_id, session=session, to=to, instance=instance,
                                  exclude_system=exclude_system, max_body_chars=max_body_chars)
        delivered = bool(result["messages"])
        # The client may start a long turn after this answer, so the dispatcher must know that it was read.
        if instance and session and not result.get("required") and (delivered or loop.time() >= pulse_due):
            principal = client_of(ctx)
            if to is None or to == principal:
                await listener_pulse(principal, instance, room, session, pool=pool,
                                     poll_s=poll_interval_s, delivered=delivered)
            pulse_due = loop.time() + PULSE_INTERVAL_S
        remaining = deadline - loop.time()
        ready = bool(result["messages"] or result.get("passport_request"))
        # Поток сообщений не должен заслонять свободную работу: ответ с ними не доживает до таймаута.
        if ((result["messages"] or (not ready and remaining <= 0))
                and instance and session and not result.get("required")
                and await _work_available(client_of(ctx), room, to, instance, session)):
            result.update(next_step="room_task_next", work_hint=invited(WORK_HINT))
            ready = True
        if ready or remaining <= 0:
            return {**result, "timed_out": not ready}
        await room_wake.wait_since(seen, min(remaining, recheck_s))


async def _work_available(actor: str, room: str, to: str | None, instance: str, session: str) -> bool:
    if room != office_room() or to not in (None, actor) or not is_executor(actor):
        return False
    from vera_shared.room.visit import idle_hint

    return await idle_hint(room, actor, instance, session)


WAIT_TOOLS = (room_inbox_wait,)
