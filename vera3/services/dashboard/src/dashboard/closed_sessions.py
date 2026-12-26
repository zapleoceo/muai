"""Закрытые входы: короткая память процесса поверх таблицы.

Дашборд работает одним процессом, поэтому закрытие видно сразу. Чужое закрытие видно через CACHE_S.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from dashboard import closed_sessions_repo as repo

CACHE_S = 15
CHECK_TIMEOUT_S = 3
log = logging.getLogger(__name__)

_open: dict[str, float] = {}  # вход → когда последний раз проверен
_closed: set[str] = set()
_closed_before = 0  # «Выйти везде»: входы не новее этой секунды закрыты
_last_login = 0


class SessionCheckUnavailable(RuntimeError):
    """База недоступна, а про этот вход ничего не известно: ни пускать, ни выгонять нельзя."""


def key_of(number: str) -> str:
    return hashlib.sha256(number.encode()).hexdigest()


def is_closed(key: str, login_at: int) -> bool:
    return key in _closed or login_at <= _closed_before


def unique_login_time() -> int:
    """Секунда входа, своя у каждого: в cookie дашборда она и есть номер входа."""
    global _last_login
    _last_login = max(int(time.time()), _last_login + 1, _closed_before + 1)
    return _last_login


def login_time() -> int:
    """Текущая секунда, но всегда позже последнего «Выйти везде»."""
    return max(int(time.time()), _closed_before + 1)


def _remember(key: str, closed: bool, before: datetime | None) -> None:
    global _closed_before
    if before is not None:
        _closed_before = max(_closed_before, _second(before))
    if closed:
        _closed.add(key)


def _second(at: datetime) -> int:
    return int(at.replace(tzinfo=UTC).timestamp())


@asynccontextmanager
async def _database() -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            yield
    except (SQLAlchemyError, OSError) as error:
        raise SessionCheckUnavailable(type(error).__name__) from error


async def refresh(key: str, login_at: int, console_sid: str = "", *, fresh: bool = False) -> None:
    """Сверить вход с базой не чаще раза в CACHE_S. Сбой базы оставляет в силе прошлый ответ."""
    if is_closed(key, login_at):
        return
    checked = _open.get(key)
    if not fresh and checked is not None and time.monotonic() - checked < CACHE_S:
        return
    try:
        async with _database():
            _remember(key, *await repo.find(key, console_sid))
    except SessionCheckUnavailable as error:
        if fresh or checked is None:
            raise
        log.warning("session check failed, last answer kept: %s", error)
    _open[key] = time.monotonic()


async def admit(key: str, login_at: int) -> int | None:
    """Секунда нового входа или None, если выдавший его вход закрыт. Всегда вопрос к базе, без кэша.

    key и login_at — вход, который выдал код. У подписи Telegram его нет: пустой key и время подписи."""
    def decide(closed: bool, before: datetime | None) -> int | None:
        _remember(key, closed, before)
        return None if is_closed(key, login_at) else unique_login_time()

    async with _database():
        return await repo.admit(key, decide)


async def close(key: str, console_sid: str = "") -> None:
    """Закрыть один вход. В этом процессе он закрыт сразу, даже если запись не удалась."""
    _closed.add(key)
    async with _database():
        await repo.revoke(key, console_sid=console_sid)


async def close_all(console_sid: str = "") -> None:
    """Закрыть все входы. Без записи в базу ничего не меняется: владелец повторит."""
    def boundary() -> datetime:
        return datetime.fromtimestamp(max(int(time.time()), _last_login, _closed_before), UTC).replace(tzinfo=None)

    async with _database():
        before = await repo.revoke(repo.ALL, boundary, console_sid)
    _remember(repo.ALL, False, before)


def forget() -> None:
    """Чистая память, как после перезапуска."""
    global _closed_before, _last_login
    _open.clear()
    _closed.clear()
    _closed_before = _last_login = 0
