"""Сбой источника в сводке коннекторов: журнал без текста ошибки и признак «нет соединения»."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from dashboard.console import outbound

log = logging.getLogger(__name__)
#: Срок приёмника в сводке. Сам сокет ждёт до 2 с, остальное — запас на разбор ответа.
RECEIVER_DEADLINE = 3.0
#: Postgres: too_many_connections, cannot_connect_now.
_REFUSED = {"53300", "57P03"}


def report(source: str, exc: BaseException, started: float | None = None) -> None:
    """Текст исключения в журнал не идёт: в нём бывают адрес сокета, почта или ключ.

    Строка пишется через `outbound`: с длительностью, одинаковые повторы свёрнуты."""
    outbound.failed("connector source failed", exc, started=started, logger=log, source=source)


def no_connection(exc: BaseException) -> bool:
    """База не дала соединение: следующее чтение ждало бы пул заново."""
    if isinstance(exc, DBAPIError):
        return exc.connection_invalidated or getattr(exc.orig, "sqlstate", None) in _REFUSED
    return isinstance(exc, (PoolTimeout, OSError)) or getattr(exc, "sqlstate", None) in _REFUSED


async def receiver(source: str, call: Callable[[], Awaitable[Any]], fallback: Any) -> Any:
    """Внешний вызов: свой срок, без сеанса базы."""
    started = outbound.now()
    try:
        async with asyncio.timeout(RECEIVER_DEADLINE):
            return await call()
    except Exception as exc:
        report(source, exc, started)
        return fallback


async def read(got: dict[str, Any], key: str, call: Callable[[], Awaitable[Any]], source: str | None = None) -> None:
    """Прочитанное кладёт в `got`. Сбой оставляет ключ пустым, отказ в соединении идёт дальше."""
    try:
        got[key] = await call()
    except Exception as exc:
        if no_connection(exc):
            raise
        report(source or key, exc)
