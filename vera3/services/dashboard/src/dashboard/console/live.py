"""Живые обновления пульта: Server-Sent Events по журналу `room_task_events`.

Кадр несёт только курсор — сигнал «обновись»; экран сам перечитывает то, что видно.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session

from dashboard.console import live_repo

POLL_S = 2.0
HEARTBEAT_S = 15.0
RETRY_MS = 3000
# id журнала выдаётся до коммита: транзакция с меньшим id может стать видна позже большей,
# поэтому окно ниже курсора перечитывается, а уже отданные id помнятся
LOOKBACK = 64
RESYNC_AFTER = 200
MAX_STREAMS = 8
# поток живёт не дольше: браузер переподключится со свежей кукой и пройдёт проверку заново
MAX_STREAM_S = 600

# продление аренды (≈86% журнала) ничего не меняет на экране: курсор двигаем, change не шлём.
# Сдвинутый курсор уходит браузеру кадром `lease` не чаще пульса — без перечитывания экрана,
# чтобы переподключение продолжало с него, а не догоняло сотни продлений и не уходило в resync
QUIET_KINDS = frozenset({"heartbeat"})

_log = logging.getLogger(__name__)
_open_streams = 0


def stream_slot_free() -> bool:
    return _open_streams < MAX_STREAMS


def parse_cursor(raw: str | None) -> int | None:
    if raw is None or not raw.strip().isdigit() or len(raw.strip()) > 18:
        return None
    return int(raw.strip())


def sse_frame(kind: str, cursor: int, payload: dict[str, object]) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {cursor}\nevent: {kind}\ndata: {data}\n\n"


@dataclass
class _Cursor:
    at: int
    seen: set[int] = field(default_factory=set)

    def remember(self, ids: list[int]) -> None:
        self.seen.update(ids)
        self.at = max([self.at, *ids])
        self.seen = {i for i in self.seen if i > self.at - LOOKBACK}


async def _known(cursor: int) -> _Cursor:
    async with get_session() as s:
        rows = await live_repo.events_after(s, max(cursor - LOOKBACK, 0), LOOKBACK)
    return _Cursor(cursor, {i for i, _ in rows if i <= cursor})


async def _resync() -> tuple[_Cursor, str]:
    async with get_session() as s:
        top = await live_repo.last_event_id(s)
    return await _known(top), sse_frame("resync", top, {"cursor": top})


async def _tick(cursor: _Cursor) -> tuple[_Cursor, str | None]:
    limit = LOOKBACK + RESYNC_AFTER + 1
    async with get_session() as s:
        rows = await live_repo.events_after(s, max(cursor.at - LOOKBACK, 0), limit)
    if sum(1 for i, _ in rows if i > cursor.at) > RESYNC_AFTER:
        return await _resync()
    fresh = [(i, k) for i, k in rows if i not in cursor.seen]
    if not fresh:
        return cursor, None
    cursor.remember([i for i, _ in fresh])
    if all(k in QUIET_KINDS for _, k in fresh):
        return cursor, None
    return cursor, sse_frame("change", cursor.at, {"cursor": cursor.at})


async def _first(after: int | None) -> tuple[_Cursor, str]:
    async with get_session() as s:
        top = await live_repo.last_event_id(s)
    if after is None or after > top:
        return await _known(top), sse_frame("hello", top, {"cursor": top})
    return await _known(after), sse_frame("hello", after, {"cursor": after})


async def change_stream(after: int | None, disconnected: Callable[[], Awaitable[bool]],
                        allowed: Callable[[], Awaitable[bool]], *,
                        poll_s: float = POLL_S, heartbeat_s: float = HEARTBEAT_S,
                        max_s: float = MAX_STREAM_S) -> AsyncIterator[str]:
    """allowed() перепроверяет сессию перед каждым чтением журнала: истекла или отозвана — поток закрыт."""
    global _open_streams
    _open_streams += 1
    started = time.monotonic()
    try:
        cursor, hello = await _first(after)
        yield f"retry: {RETRY_MS}\n{hello}"
        sent = cursor.at
        quiet = 0.0
        while not await disconnected():
            if not await allowed() or time.monotonic() - started >= max_s:
                break
            cursor, frame = await _tick(cursor)
            if frame is not None:
                quiet, sent = 0.0, cursor.at
                yield frame
            elif quiet >= heartbeat_s:
                quiet = 0.0
                yield sse_frame("lease", cursor.at, {"cursor": cursor.at}) if cursor.at > sent else ": ping\n\n"
                sent = cursor.at
            # LISTEN/NOTIFY нет на SQLite и в пуле asyncpg: один индексный запрос раз в 2 с дешевле
            await asyncio.sleep(poll_s)
            quiet += poll_s
    except (SQLAlchemyError, OSError) as error:
        _log.warning("console stream stopped: %s", type(error).__name__)
    finally:
        _open_streams -= 1
