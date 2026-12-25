"""Будильник потоков пульта: Postgres LISTEN на канале `console_live`.

NOTIFY шлют триггеры миграции 100 (полезная нагрузка — имя темы). Сигнал будит тикер и
говорит, какие темы перечитать (`topic_versions`). Без Postgres (SQLite в тестах) или при
обрыве соединения (`listening` ложно) тикер на каждом тике читает всё, как раньше — раз в `POLL_S`.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import asyncpg
from vera_shared.db.engine import database_url

CHANNEL = "console_live"

_log = logging.getLogger(__name__)
_version = 0
_topics: dict[str, int] = {}
# Переподключение LISTEN: NOTIFY за время обрыва потеряны — потоки шлют `resync`.
_reconnects = 0
_connected_once = False
_cond: asyncio.Condition | None = None
_conn: Any = None
_lock: asyncio.Lock | None = None
_loop: asyncio.AbstractEventLoop | None = None


def _condition() -> asyncio.Condition:
    """Примитивы asyncio и соединение asyncpg привязаны к циклу: на новом цикле — новые."""
    global _cond, _conn, _lock, _loop
    loop = asyncio.get_running_loop()
    if _cond is None or _loop is not loop:
        _cond, _conn, _lock, _loop = asyncio.Condition(), None, asyncio.Lock(), loop
    return _cond


async def bump(topic: str) -> None:
    _topics[topic] = _topics.get(topic, 0) + 1
    await wake()


async def wake() -> None:
    """Разбудить тикер без сигнала темы: подключился новый поток."""
    global _version
    cond = _condition()
    async with cond:
        _version += 1
        cond.notify_all()


def version() -> int:
    return _version


def reconnects() -> int:
    return _reconnects


def topic_versions() -> dict[str, int]:
    """Счётчики NOTIFY по темам: поток сравнивает их со своим снимком."""
    return dict(_topics)


def listening() -> bool:
    """LISTEN на связи в этом цикле: сигналы тем доходят, тикер читает только темы с NOTIFY."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    return _conn is not None and _loop is loop and not _conn.is_closed()


def _on_notify(_c: Any, _pid: int, _channel: str, payload: str) -> None:
    asyncio.get_running_loop().create_task(bump(payload or "tasks"))


def _on_close(_closed: Any) -> None:
    global _conn
    _conn = None


async def _ensure_listener() -> None:
    global _conn, _connected_once, _reconnects
    url = database_url()
    if not url.startswith("postgresql"):
        return
    _condition()
    if _conn is not None and not _conn.is_closed():
        return
    assert _lock is not None
    async with _lock:
        if _conn is not None and not _conn.is_closed():
            return
        try:
            conn = await asyncpg.connect(url.replace("+asyncpg", "", 1), timeout=5)
            await conn.add_listener(CHANNEL, _on_notify)
            conn.add_termination_listener(_on_close)
        except (OSError, asyncpg.PostgresError, TimeoutError) as e:
            _log.warning("console live: LISTEN unavailable, polling: %s", type(e).__name__)
            return
        _conn = conn
        if _connected_once:
            _reconnects += 1
            await bump("*")
        _connected_once = True


async def wait_since(seen: int, timeout: float) -> int:
    """Ждёт NOTIFY после версии `seen` не дольше `timeout`; возвращает текущую версию."""
    await _ensure_listener()
    cond = _condition()
    async with cond:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(cond.wait_for(lambda: _version != seen), timeout)
    return _version
