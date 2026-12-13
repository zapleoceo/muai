"""Отказы `sql_query` — наружу коротким кодом и фиксированной причиной.

mcp 2.x показывает клиенту текст только у ToolError; без этого любой отказ выглядел как
«Error executing tool sql_query», и агент не мог отличить опечатку от таймаута. Текст
исключения базы наружу не идёт: в нём имена объектов и фрагменты запроса. Причина
берётся из SQLSTATE по таблице ниже; неизвестное остаётся `query_failed` с кодом.
"""
from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.exc import DBAPIError

from vera_mcp.ro_engine import ReadOnlyUnavailable
from vera_mcp.sql_guard import STATEMENT_TIMEOUT_MS, SqlRejected

_BY_STATE: dict[str, str] = {
    "42601": "syntax_error: the query is not valid SQL",
    "42P01": "undefined_table: a table in the query does not exist",
    "42703": "undefined_column: a column in the query does not exist",
    "42883": "undefined_function: a function or operator in the query does not exist "
             "for these argument types",
    "42501": "permission_denied: a table or function in the query is not readable "
             "by sql_query",
    "57014": f"timeout: the query ran longer than {STATEMENT_TIMEOUT_MS // 1000} s",
    "25006": "read_only: sql_query cannot change data",
}
_BY_CLASS: dict[str, str] = {
    "22": "data_error: a value in the query has the wrong type or is out of range",
    "42": "invalid_query: the query refers to something that does not exist or is "
          "not allowed",
    "53": "busy: the database is out of resources, retry later",
}


def sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return state if isinstance(state, str) and len(state) == 5 else None


def sql_error_text(exc: Exception) -> str | None:
    """Текст для клиента или None — тогда ошибка остаётся непрозрачной."""
    if isinstance(exc, SqlRejected):
        return f"rejected: {exc}"
    if isinstance(exc, ReadOnlyUnavailable):
        return "unavailable: sql_query is not configured on this server"
    if isinstance(exc, DBAPIError):
        state = sqlstate(exc)
        if state is None:
            return "query_failed: the database refused the query"
        reason = _BY_STATE.get(state) or _BY_CLASS.get(state[:2])
        return f"{reason} (SQLSTATE {state})" if reason else (
            f"query_failed: the database refused the query (SQLSTATE {state})")
    return None


def explain_sql_error(exc: Exception) -> ToolError | None:
    text = sql_error_text(exc)
    return ToolError(text) if text is not None else None
