"""Run a transaction again when Postgres itself cancels it: a deadlock (40P01) or a serialization failure (40001).

Postgres picks one transaction of a deadlock and rolls it back whole, so a repeat in a new session is safe. It is safe
only for a transaction that does nothing outside the database: a message or a card written to a table goes away with the
rollback, `pg_notify` is delivered at commit only. Every other error is the caller's.
"""
from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session

log = logging.getLogger(__name__)

T = TypeVar("T")
#: All tries, the first one included.
ATTEMPTS = 3
#: A random pause in seconds before a repeat, so that the two sides of a deadlock do not meet again at once.
PAUSE_S = (0.02, 0.2)
_CANCELLED = frozenset(("40P01", "40001"))


class TransactionCancelled(RuntimeError):
    """Postgres cancelled every try. Nothing was written."""


def _was_cancelled(error: BaseException) -> bool:
    """Postgres rolled the transaction back by itself, and a repeat may succeed."""
    if not isinstance(error, DBAPIError):
        return False
    source = error.orig
    code = getattr(source, "sqlstate", None) or getattr(getattr(source, "__cause__", None), "sqlstate", None)
    return code in _CANCELLED


async def _pause() -> None:
    await asyncio.sleep(random.uniform(*PAUSE_S))


async def run_transaction(work: Callable[[AsyncSession], Awaitable[T]], *, attempts: int = ATTEMPTS) -> T:
    """The whole of `work` in a new session at every try, committed when it returns.

    The error of `work` that is not a cancellation by Postgres goes up at once, unchanged. When every try was
    cancelled, `TransactionCancelled` is raised. `work` must write nothing outside the database."""
    for number in range(1, attempts + 1):
        try:
            async with get_session() as db:
                return await work(db)
        except DBAPIError as error:
            if not _was_cancelled(error):
                raise
            log.warning("transaction cancelled by Postgres, try %d of %d", number, attempts)
            if number == attempts:
                raise TransactionCancelled from error
            await _pause()
    raise AssertionError("attempts must be at least 1")
