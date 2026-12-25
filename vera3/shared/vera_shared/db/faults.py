"""Who is at fault when a record cannot be stored: the record or the database.

For queues that give up on a hopeless record. An outage must never count against a good one.
"""
from __future__ import annotations

from enum import Enum

import asyncpg
from sqlalchemy.exc import DBAPIError, SQLAlchemyError, StatementError

#: Postgres refuses this very content: bad data, a broken constraint, a value over a limit.
_REFUSED_DATA = ("22", "23", "54")
_STATEMENT_TIMEOUT = "57014"


class Fault(Enum):
    RECORD = "record"     # refused content, or an error that has nothing to do with the database
    UNCLEAR = "unclear"   # a load peak or a record that is always too heavy: only time tells
    OUTAGE = "outage"     # connection, lock, restart, full disk: says nothing about the record


def fault_of(error: Exception) -> Fault:
    if isinstance(error, StatementError) and not isinstance(error, DBAPIError):
        return Fault.RECORD   # its values could not even be turned into parameters
    source = error.orig if isinstance(error, DBAPIError) else error   # the driver raises bare errors on connect
    code = getattr(source, "sqlstate", None)
    if code:
        if code.startswith(_REFUSED_DATA):
            return Fault.RECORD
        return Fault.UNCLEAR if code == _STATEMENT_TIMEOUT else Fault.OUTAGE
    if isinstance(error, DBAPIError):
        lost = error.connection_invalidated or isinstance(source.__cause__ or source, OSError)
        return Fault.OUTAGE if lost else Fault.UNCLEAR
    # OSError covers ConnectionError and TimeoutError.
    outage = (SQLAlchemyError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
    return Fault.OUTAGE if isinstance(error, outage) else Fault.RECORD
