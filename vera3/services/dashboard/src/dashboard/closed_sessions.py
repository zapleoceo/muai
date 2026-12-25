"""Закрытые входы: короткая память процесса поверх таблицы.

Дашборд работает одним процессом, поэтому закрытие видно сразу. Чужое закрытие видно через CACHE_S.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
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


async def _ask(key: str, console_sid: str = "") -> None:
    """Прочитать из базы закрытие этого входа и время «Выйти везде»."""
    global _closed_before
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            closed, before = await repo.find(key, console_sid)
    except (SQLAlchemyError, OSError) as error:
        raise SessionCheckUnavailable(type(error).__name__) from error
    if before is not None:
        _closed_before = max(_closed_before, int(before.replace(tzinfo=UTC).timestamp()))
    if closed:
        _closed.add(key)


async def refresh(key: str, login_at: int, console_sid: str = "") -> None:
    """Сверить вход с базой не чаще раза в CACHE_S. Сбой базы оставляет в силе прошлый ответ."""
    if is_closed(key, login_at):
        return
    checked = _open.get(key)
    if checked is not None and time.monotonic() - checked < CACHE_S:
        return
    try:
        await _ask(key, console_sid)
    except SessionCheckUnavailable as error:
        if checked is None:
            raise
        log.warning("session check failed, last answer kept: %s", error)
    _open[key] = time.monotonic()


async def open_now(key: str, issued: int) -> bool:
    """Перед выдачей нового входа: всегда вопрос к базе, без кэша; сбой — SessionCheckUnavailable.

    key — вход, который выдал код; у подписи Telegram его нет (пустая строка), важно только время."""
    await _ask(key)
    return not is_closed(key, issued)


async def close(key: str, console_sid: str = "") -> None:
    """Закрыть один вход. В этом процессе он закрыт сразу, даже если запись не удалась."""
    _closed.add(key)
    await _write(key, None, console_sid)


async def close_all(console_sid: str = "") -> None:
    """Закрыть все входы. Без записи в базу ничего не меняется: владелец повторит."""
    global _closed_before
    before = max(int(time.time()), _last_login)
    await _write(repo.ALL, datetime.fromtimestamp(before, UTC).replace(tzinfo=None), console_sid)
    _closed_before = max(_closed_before, before)


async def _write(key: str, at: datetime | None, console_sid: str) -> None:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            await repo.revoke(key, at, console_sid)
    except (SQLAlchemyError, OSError) as error:
        raise SessionCheckUnavailable(type(error).__name__) from error


def forget() -> None:
    """Чистая память, как после перезапуска."""
    global _closed_before, _last_login
    _open.clear()
    _closed.clear()
    _closed_before = _last_login = 0
