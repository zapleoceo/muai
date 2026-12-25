"""Сбой базы не вина записи; отвергнутые данные и негодные параметры вина записи."""
from __future__ import annotations

import asyncpg
import pytest
from sqlalchemy import JSON, bindparam, text
from sqlalchemy.exc import DBAPIError, InterfaceError, StatementError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from vera_shared.db.faults import Fault, fault_of


def _wrapped(code: str | None = None, cause: Exception | None = None, lost: bool = False) -> DBAPIError:
    orig = Exception("driver")
    orig.sqlstate = code
    orig.__cause__ = cause
    return DBAPIError("INSERT", {}, orig, connection_invalidated=lost)


@pytest.mark.parametrize("code", ["22021", "22P02", "23505", "54000"])
def test_refused_content(code):
    assert fault_of(_wrapped(code)) is Fault.RECORD


@pytest.mark.parametrize("error", [
    *[_wrapped(code) for code in ("57P01", "57P03", "08006", "40P01", "55P03", "53100")],
    _wrapped(lost=True), _wrapped(cause=ConnectionResetError()), PoolTimeout(), TimeoutError(),
    ConnectionRefusedError(), asyncpg.CannotConnectNowError("starting up"), asyncpg.InterfaceError("closed"),
], ids=lambda e: type(e).__name__)
def test_outage(error):
    assert fault_of(error) is Fault.OUTAGE


def test_slow_query_and_nameless_driver_error_are_unclear():
    assert fault_of(_wrapped("57014")) is Fault.UNCLEAR
    assert fault_of(InterfaceError("INSERT", {}, Exception("too many arguments"))) is Fault.UNCLEAR


@pytest.mark.asyncio
async def test_value_that_cannot_become_a_parameter(sqlite_db):
    with pytest.raises(StatementError) as caught:
        async with sqlite_db() as s:
            await s.execute(text("SELECT :v").bindparams(bindparam("v", type_=JSON)), {"v": object()})
    assert not isinstance(caught.value, DBAPIError) and fault_of(caught.value) is Fault.RECORD


def test_other_errors_belong_to_the_record():
    assert fault_of(ValueError()) is Fault.RECORD
