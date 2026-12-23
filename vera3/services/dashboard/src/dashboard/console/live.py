"""Живые обновления пульта: Server-Sent Events с темами (docs/console-live-store.md).

Кадр `change` несёт `{topic, cursor}` — сигнал «в теме новое»; клиентское хранилище само
запрашивает изменения темы с этого курсора. `id:` кадра — всегда курсор темы `tasks`
(журнал `room_task_events`): по нему переподключение продолжает без пропусков.
Базу опрашивает один тикер на процесс (`live_ticker`): его будит LISTEN `console_live` (`live_hub`),
резерв — раз в `POLL_S`. Вход каждый поток проверяет сам на каждом тике.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session

from dashboard.console import live_hub, live_repo, live_ticker, live_topics

POLL_S = 2.0
HEARTBEAT_S = 15.0
RETRY_MS = 3000
# id журнала выдаётся до коммита: транзакция с меньшим id может стать видна позже большей,
# поэтому окно ниже курсора перечитывается, а уже отданные id помнятся
LOOKBACK = 64
# Ниже окна LOOKBACK поздний коммит ищется счётом событий в хвосте (TAIL id) раз в TAIL_EVERY
# тиков: число выросло — кадр `resync`, клиент перечитывает всё, что видно.
TAIL = 1024
TAIL_EVERY = 5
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
    tail: tuple[int, int, int] | None = None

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
    return await _known(top), sse_frame("resync", top, {"topic": "tasks", "cursor": top})


async def _tick(cursor: _Cursor,
                snap: live_ticker.Snapshot | None = None) -> tuple[_Cursor, str | None]:
    """Журнал берётся из общего снимка; отставший ниже его окна поток догоняет своим чтением."""
    floor = max(cursor.at - LOOKBACK, 0)
    if snap is not None and snap.covers(floor):
        rows = [row for row in snap.rows if row[0] > floor]
    else:
        async with get_session() as s:
            rows = await live_repo.events_after(s, floor, LOOKBACK + RESYNC_AFTER + 1)
    if sum(1 for i, _ in rows if i > cursor.at) > RESYNC_AFTER:
        return await _resync()
    fresh = [(i, k) for i, k in rows if i not in cursor.seen]
    if not fresh:
        return cursor, None
    cursor.remember([i for i, _ in fresh])
    if all(k in QUIET_KINDS for _, k in fresh):
        return cursor, None
    return cursor, sse_frame("change", cursor.at, {"topic": "tasks", "cursor": cursor.at})


async def _late_commit(cursor: _Cursor) -> bool:
    """Хвост (at-TAIL, at-LOOKBACK]: пересчитать прошлое окно и запомнить текущее."""
    high = max(cursor.at - LOOKBACK, 0)
    low = max(high - TAIL, 0)
    async with get_session() as s:
        late = False
        if cursor.tail is not None:
            old_low, old_high, count = cursor.tail
            late = await live_repo.events_between(s, old_low, old_high) != count
        cursor.tail = (low, high, await live_repo.events_between(s, low, high))
    return late


def _reader(at: int) -> live_ticker.Read:
    """Чтение тика для всех потоков: от пользователя и его прав здесь ничего не зависит."""
    window, late_at = _Cursor(at), 0

    async def read(seq: int) -> live_ticker.Snapshot:
        nonlocal late_at
        versions = live_hub.topic_versions()
        floor, limit = max(window.at - LOOKBACK, 0), LOOKBACK + RESYNC_AFTER + 1
        async with get_session() as s:
            rows = await live_repo.events_after(s, floor, limit)
            truncated = len(rows) == limit
            window.at = max([window.at, *(i for i, _ in rows)])
            if truncated:
                window.at = max(window.at, await live_repo.last_event_id(s))
        if seq % TAIL_EVERY == 1 and await _late_commit(window):
            late_at = seq
        return live_ticker.Snapshot(seq=seq, floor=floor, rows=rows, truncated=truncated, late_at=late_at,
                                    topics=await live_topics.probe_all(), versions=versions)

    return read


async def _first(after: int | None) -> _Cursor:
    async with get_session() as s:
        top = await live_repo.last_event_id(s)
    return await _known(top if after is None or after > top else after)


def _topic_frames(at: int, seen: dict[str, str], fresh: dict[str, str],
                  notified: dict[str, int], versions: dict[str, int]) -> str:
    """Тема меняется, если сдвинулся её курсор или о ней пришёл NOTIFY (правка без нового id)."""
    return "".join(sse_frame("change", at, {"topic": topic, "cursor": value})
                   for topic, value in fresh.items()
                   if value != seen.get(topic) or versions.get(topic) != notified.get(topic))


async def _signed_in(allowed: Callable[[], Awaitable[bool]]) -> bool:
    try:
        return await allowed()
    except (SQLAlchemyError, OSError):
        # база моргнула: поток не рвём, экран продолжает обновляться
        return True


async def change_stream(after: int | None, disconnected: Callable[[], Awaitable[bool]],
                        allowed: Callable[[], Awaitable[bool]], *,
                        poll_s: float = POLL_S, heartbeat_s: float = HEARTBEAT_S,
                        max_s: float = MAX_STREAM_S) -> AsyncIterator[str]:
    """allowed() перепроверяет сессию перед каждой отдачей снимка: истекла или отозвана — поток закрыт."""
    global _open_streams
    _open_streams += 1
    started = time.monotonic()
    ticker: live_ticker.Ticker | None = None
    try:
        cursor = await _first(after)
        notified, reconnects = live_hub.topic_versions(), live_hub.reconnects()
        topics = await live_topics.probe_all()
        hello = sse_frame("hello", cursor.at, {"cursor": cursor.at,
                                               "topics": {"tasks": str(cursor.at), **topics}})
        ticker = live_ticker.attach(lambda: _reader(cursor.at), poll_s)
        seen = ticker.started
        # пропущенное за обрыв уходит сразу, а не через POLL_S
        await live_hub.wake()
        yield f"retry: {RETRY_MS}\n{hello}"
        sent = cursor.at
        last_frame = time.monotonic()
        while not await disconnected():
            snap = await ticker.after(seen)
            if not await _signed_in(allowed) or time.monotonic() - started >= max_s:
                break
            cursor, frame = await _tick(cursor, snap)
            lost = live_hub.reconnects() != reconnects
            if lost or snap.late_at > seen:
                # NOTIFY за обрыв LISTEN или коммит ниже окна могли потеряться: перечитать всё
                reconnects = live_hub.reconnects()
                cursor = await _known(cursor.at)
                frame = sse_frame("resync", cursor.at, {"topic": "*", "cursor": cursor.at})
            frames = (frame or "") + _topic_frames(cursor.at, topics, snap.topics, notified, snap.versions)
            topics, notified, seen = snap.topics, snap.versions, snap.seq
            if frames:
                last_frame, sent = time.monotonic(), cursor.at
                yield frames
            elif time.monotonic() - last_frame >= heartbeat_s:
                last_frame = time.monotonic()
                yield sse_frame("lease", cursor.at, {"cursor": cursor.at}) if cursor.at > sent else ": ping\n\n"
                sent = cursor.at
    except (SQLAlchemyError, OSError) as error:
        _log.warning("console stream stopped: %s", type(error).__name__)
    finally:
        if ticker is not None:
            live_ticker.detach(ticker)
        _open_streams -= 1
