"""sql_query: что видит клиент при отказе — короткий код, без текста базы."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import DBAPIError
from vera_mcp import read_tools
from vera_mcp.ro_engine import ReadOnlyUnavailable
from vera_mcp.sql_errors import sql_error_text
from vera_mcp.sql_guard import SqlRejected

INTERNAL = 'relation "telegram_sessions" at character 15, user vera_ro, host 10.0.0.5'


class _Driver(Exception):
    def __init__(self, state: str | None) -> None:
        super().__init__(INTERNAL)
        self.sqlstate = state


def _db_error(state: str | None) -> DBAPIError:
    return DBAPIError("SELECT secret FROM telegram_sessions", None, _Driver(state))


CASES = [
    ("42601", "syntax_error"),
    ("42P01", "undefined_table"),
    ("42703", "undefined_column"),
    ("42883", "undefined_function"),
    ("42501", "permission_denied"),
    ("57014", "timeout"),
    ("25006", "read_only"),
    ("22P02", "data_error"),
    ("42803", "invalid_query"),
    ("53300", "busy"),
    ("XX000", "query_failed"),
]


@pytest.mark.parametrize(("state", "code"), CASES)
def test_database_error_becomes_a_code_with_its_sqlstate(state, code):
    text = sql_error_text(_db_error(state))
    assert text.startswith(f"{code}: ")
    assert text.endswith(f"(SQLSTATE {state})")
    assert "telegram_sessions" not in text and "vera_ro" not in text


def test_database_error_without_a_sqlstate_stays_generic():
    assert sql_error_text(_db_error(None)) == "query_failed: the database refused the query"


def test_parser_rejection_and_missing_role_are_explained():
    assert sql_error_text(SqlRejected("only SELECT / WITH queries are allowed")) == (
        "rejected: only SELECT / WITH queries are allowed")
    text = sql_error_text(ReadOnlyUnavailable("MCP_RO_DATABASE_URL is not set"))
    assert text == "unavailable: sql_query is not configured on this server"


def test_unexpected_errors_are_not_explained():
    assert sql_error_text(RuntimeError(INTERNAL)) is None
    assert sql_error_text(ValueError(INTERNAL)) is None


async def _call(sql: str) -> Any:
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("sql-errors")
    server.tool()(read_tools.sql_query)
    return await server.call_tool("sql_query", {"sql": sql})


@pytest.mark.asyncio
async def test_client_sees_the_code_and_no_database_text(monkeypatch):
    monkeypatch.setattr(read_tools, "run_readonly", AsyncMock(side_effect=_db_error("57014")))
    with pytest.raises(Exception) as caught:  # noqa: PT011 — так SDK отдаёт отказ клиенту
        await _call("SELECT pg_sleep(60)")
    seen = str(caught.value)
    assert "timeout: the query ran longer than 10 s (SQLSTATE 57014)" in seen
    assert "telegram_sessions" not in seen and "vera_ro" not in seen


@pytest.mark.asyncio
async def test_client_sees_why_the_parser_refused():
    with pytest.raises(Exception) as caught:  # noqa: PT011
        await _call("DELETE FROM events")
    assert "rejected: only SELECT / WITH queries are allowed" in str(caught.value)


@pytest.mark.asyncio
async def test_unexpected_error_stays_opaque_for_the_client(monkeypatch):
    monkeypatch.setattr(read_tools, "run_readonly", AsyncMock(side_effect=RuntimeError(INTERNAL)))
    with pytest.raises(Exception) as caught:  # noqa: PT011
        await _call("SELECT 1")
    seen = str(caught.value)
    assert "telegram_sessions" not in seen and "10.0.0.5" not in seen
