"""Сигналы для блокирующего room_inbox_wait: будят только тех, кого запись касается.

Источник — Postgres LISTEN. Канал `room_messages` шлёт запись сообщения
(`vera_shared.room.messages`) в своей транзакции, с комнатой и адресатом. Канал `console_live`,
тема `tasks`, шлёт триггер журнала карточек (миграция 100): процесс один раз читает свободные
карточки и будит ожидающих, если появилась новая. Свой room_post зовёт `bump()` ещё и напрямую.
Сигнал только будит: что именно пришло, ожидающий читает из БД.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import asyncpg
from vera_shared.db.engine import database_url
from vera_shared.office.intake_common import office_room
from vera_shared.room.free_cards import Card, free_cards
from vera_shared.room.messages import NOTIFY_CHANNEL
from vera_shared.timeutil import utc_naive_now

from vera_mcp.room_oauth import configured_agents

log = logging.getLogger(__name__)

CARDS_CHANNEL, CARDS_TOPIC = "console_live", "tasks"

_conn: Any = None
_connect_lock: asyncio.Lock | None = None
_loop: asyncio.AbstractEventLoop | None = None


class Waiter:
    """Один ожидающий запрос. Сигнал снимают до чтения БД: пришедшее после чтения не теряется."""

    def __init__(self, room: str, agent: str, session: str | None) -> None:
        self.room, self.agent, self.session = room, agent, session
        self.event = asyncio.Event()
        self.everything = False

    def take(self) -> bool:
        """Снять сигнал. True — общий сигнал: проверить и то, что приходит не сообщением."""
        everything, self.everything = self.everything, False
        self.event.clear()
        return everything


_waiters: set[Waiter] = set()


@contextmanager
def waiting(room: str, agent: str, session: str | None) -> Iterator[Waiter]:
    waiter = Waiter(room, agent, session)
    _waiters.add(waiter)
    try:
        yield waiter
    finally:
        _waiters.discard(waiter)


def _wake_message(room: str, to: str | None) -> None:
    # Адресат, который не агент, — метка сессии: чья она, решает общий запрос входящих.
    named = to if to in configured_agents() else None
    for waiter in _waiters:
        if waiter.room == room and named in (None, waiter.agent):
            waiter.event.set()


def _wake_all() -> None:
    for waiter in _waiters:
        waiter.everything = True
        waiter.event.set()


async def wait_since(waiter: Waiter, timeout: float) -> bool:
    """True — с последнего `take` пришёл сигнал; False — вышел срок."""
    try:
        await asyncio.wait_for(waiter.event.wait(), max(timeout, 0))
    except TimeoutError:
        return False
    return True


async def bump(to: str | None = None, *, room: str | None = None) -> None:
    """Сообщение в `room` для `to` (None — всем). Без комнаты будит всех."""
    if room is None:
        _wake_all()
    else:
        _wake_message(room, to)


# ─── Свободные карточки ──────────────────────────────────────────────────────
_free: set[Card] | None = None          # что было свободно при прошлом чтении
_news: dict[str | None, datetime] = {}  # для кого и когда появилась новая
_scan: asyncio.Task[None] | None = None
_scan_again = False
_scanned_at = float("-inf")


def version(session: str | None) -> datetime | None:
    """Версия свободной очереди: когда последний раз появилась карточка для всех или для этой сессии."""
    return max((at for at in (_news.get(None), _news.get(session)) if at), default=None)


async def _scan_cards() -> None:
    global _free, _scan_again, _scanned_at
    while _scan_again:
        _scan_again = False
        now_free = await free_cards(office_room())
        _scanned_at = time.monotonic()
        fresh = now_free - _free if _free is not None else set()
        _free = now_free
        names = {name for _, name in fresh}
        _news.update(dict.fromkeys(names, utc_naive_now()))
        for waiter in _waiters:
            if waiter.room == office_room() and (None in names or waiter.session in names):
                waiter.event.set()


def _scanned(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (error := task.exception()):
        log.warning("room wake: reading free cards failed: %s", type(error).__name__)


def scan_cards(max_age_s: float = 0) -> None:
    """Перечитать свободные карточки в фоне, если прошлое чтение старше `max_age_s`. Сигналы подряд сливаются."""
    global _scan, _scan_again
    if time.monotonic() - _scanned_at < max_age_s:
        return
    _scan_again = True
    if _scan is None or _scan.done():
        _scan = asyncio.get_running_loop().create_task(_scan_cards())
        _scan.add_done_callback(_scanned)


# ─── LISTEN ──────────────────────────────────────────────────────────────────
def _on_message(_conn: Any, _pid: int, _channel: str, payload: str) -> None:
    try:
        signal = json.loads(payload)
        room, to = signal["room"], signal["to"]
    except (ValueError, KeyError, TypeError):   # служба прошлой версии шлёт только имя комнаты
        room, to = payload, None
    _wake_message(room, to)


def _on_live(_conn: Any, _pid: int, _channel: str, topic: str) -> None:
    if topic == CARDS_TOPIC:
        scan_cards()


def _on_close(_closed: Any) -> None:
    global _conn
    _conn = None
    _wake_all()   # сигналы больше не придут: переподключиться и перечитать


def _bind_loop() -> asyncio.Lock:
    """Примитивы asyncio и соединение asyncpg привязаны к циклу: на новом цикле — новые."""
    global _conn, _connect_lock, _loop, _free, _scan, _scanned_at
    loop = asyncio.get_running_loop()
    if _connect_lock is None or _loop is not loop:
        _conn, _connect_lock, _loop = None, asyncio.Lock(), loop
        _free, _scan, _scanned_at = None, None, float("-inf")
        _news.clear()
    return _connect_lock


async def ensure_listener() -> None:
    global _conn
    lock = _bind_loop()
    url = database_url()
    if not url.startswith("postgresql") or (_conn is not None and not _conn.is_closed()):
        return
    async with lock:
        if _conn is not None and not _conn.is_closed():
            return
        try:
            conn = await asyncpg.connect(url.replace("+asyncpg", "", 1), timeout=10)
            await conn.add_listener(NOTIFY_CHANNEL, _on_message)
            await conn.add_listener(CARDS_CHANNEL, _on_live)
            conn.add_termination_listener(_on_close)
        except (OSError, asyncpg.PostgresError, TimeoutError) as e:
            log.warning("room wake: LISTEN unavailable, falling back to recheck: %s",
                        type(e).__name__)
            return
        _conn = conn
        scan_cards()   # точка отсчёта и всё, что пришло без связи
