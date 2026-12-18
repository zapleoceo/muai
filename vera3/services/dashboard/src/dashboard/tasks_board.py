"""Доска пульта одним заходом: очередь и закрытия за сутки для /queue и ленты входящих.

Без кэша: каждый запрос читает базу. Одновременные запросы ждут одно чтение (single-flight);
результат после ответа не хранится, поэтому запрос, пришедший после записи и после конца
текущего чтения, видит запись сразу.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.room.attention import attention
from vera_shared.room.task_attention import attention_map
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo
from dashboard.office_voice_delivery import load_voice_delivery
from dashboard.tasks_service import TaskItem, split_tabs, task_item

DONE_WINDOW = timedelta(hours=24)
# чтение, начатое для другого «сейчас», не подходит: состояние задач считается от `now`
JOIN_WINDOW_S = 1.0


@dataclass(frozen=True)
class Board:
    tabs: dict[str, list[TaskItem]]
    recent_done: list[TaskItem]


async def load_board(now: datetime) -> Board:
    async with get_session() as s:
        queue, done = await tasks_repo.board_rows(s, now - DONE_WINDOW)
        amap = await attention_map(s, queue, now)
        rows = list({(r.room, r.task_id): r for r in (*queue, *done)}.values())
        delivery = await load_voice_delivery(s, rows, now)
        closed = await tasks_repo.closed_times(s, list(delivery))

    def item(row, att) -> TaskItem:
        key = (row.room, row.task_id)
        return task_item(row, att, delivery.get(key), now, closed.get(key))

    return Board(split_tabs([item(r, amap[(r.room, r.task_id)]) for r in queue]),
                 [item(r, attention(r, now)) for r in done])


_flight: tuple[datetime, asyncio.Task[Board]] | None = None


def _shared(now: datetime) -> asyncio.Task[Board]:
    global _flight
    loop = asyncio.get_running_loop()
    if _flight is not None:
        started, task = _flight
        if (not task.done() and task.get_loop() is loop
                and abs((now - started).total_seconds()) <= JOIN_WINDOW_S):
            return task
    task = loop.create_task(load_board(now))
    _flight = (now, task)
    return task


async def load_board_shared(now: datetime | None = None) -> Board:
    """`load_board`, общий для одновременных запросов; вызывающий получает свои копии списков."""
    board = await asyncio.shield(_shared(now or utc_naive_now()))
    return Board({k: list(v) for k, v in board.tabs.items()}, list(board.recent_done))
