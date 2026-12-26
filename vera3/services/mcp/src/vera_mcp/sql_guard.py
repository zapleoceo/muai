"""`sql_query`: произвольный SELECT/WITH только на чтение.

Защищают база и соединение, а не разбор текста:

1. Роль `vera_ro` (`ro_engine`): не суперпользователь, SELECT только на таблицы с содержимым мозга.
2. Транзакция `READ ONLY` со `statement_timeout`, после чтения всегда откат (`run_readonly`).
3. Своё соединение на каждый вызов: состояние сеанса следующему не достаётся.

Разбор (`validate_sql`) следит за одним оператором SELECT/WITH, целой обёрткой с LIMIT
и немногими функциями, которые роль и транзакция не останавливают (`_FORBIDDEN_FUNCS`).
Изменения данных, DDL и блокировки строк отвергает сама база.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection
from vera_shared.redact_view import redact_tree, redact_view

from vera_mcp.ro_engine import ro_connection

STATEMENT_TIMEOUT_MS = 10_000
MAX_ROWS = 500
MAX_CELL_CHARS = 2_000

# Только то, что роль и READ ONLY не останавливают. Остальное отвергает база, список не дополнять без нужды.
_FORBIDDEN_FUNCS = (
    "set_config", "pg_terminate_backend", "pg_cancel_backend",
    "pg_advisory_lock", "pg_advisory_xact_lock", "pg_try_advisory_lock",
    "query_to_xml", "query_to_xml_and_xmlschema", "query_to_xmlschema",
)
_FUNC_RE = re.compile(r"\b(" + "|".join(_FORBIDDEN_FUNCS) + r")\b", re.I)
_DOLLAR_TAG_RE = re.compile(r"\$[A-Za-z_]*\$")


class SqlRejected(ValueError):
    """Запрос не прошёл проверку; сообщение объясняет почему."""


def _skip_quoted(sql: str, i: int, quote: str) -> int:
    """Индекс после закрывающей кавычки (`''` и `""` — экранирование)."""
    n = len(sql)
    i += 1
    while i < n:
        if sql[i] == quote:
            if i + 1 < n and sql[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    raise SqlRejected("unterminated quoted string")


def _skip_block_comment(sql: str, i: int) -> int:
    depth = 0
    n = len(sql)
    while i < n:
        if sql.startswith("/*", i):
            depth += 1
            i += 2
        elif sql.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise SqlRejected("unterminated /* comment")


def strip_literals(sql: str) -> str:
    """SQL без комментариев; строки и идентификаторы в кавычках заменены на ''."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            nl = sql.find("\n", i)
            i = n if nl < 0 else nl
        elif sql.startswith("/*", i):
            i = _skip_block_comment(sql, i)
            out.append(" ")
        elif ch in "'\"":
            i = _skip_quoted(sql, i, ch)
            out.append("''")
        elif ch == "$" and (m := _DOLLAR_TAG_RE.match(sql, i)):
            end = sql.find(m.group(0), m.end())
            if end < 0:
                raise SqlRejected("unterminated dollar-quoted string")
            i = end + len(m.group(0))
            out.append("''")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_sql(sql: str) -> str:
    """Вернуть оператор без хвостового `;` или бросить SqlRejected."""
    code = strip_literals(sql).strip()
    while code.endswith(";"):
        code = code[:-1].rstrip()
    if not code:
        raise SqlRejected("empty query")
    if ";" in code:
        raise SqlRejected("only a single statement is allowed")
    first = re.match(r"[A-Za-z]+", code)
    if first is None or first.group(0).lower() not in {"select", "with"}:
        raise SqlRejected("only SELECT / WITH queries are allowed")
    if m := _FUNC_RE.search(code):
        raise SqlRejected(f"'{m.group(0).lower()}' is not allowed in a read-only query")
    if not _parentheses_balanced(code):
        # своя `)` закрыла бы подзапрос обёртки раньше LIMIT — см. limited_sql
        raise SqlRejected("unbalanced parentheses")
    return sql.strip().rstrip(";").rstrip()


def _parentheses_balanced(code: str) -> bool:
    depth = 0
    for ch in code:
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            return False
    return depth == 0


def limited_sql(statement: str, cap: int) -> str:
    """Проверенный запрос под внешним LIMIT; лишняя строка — признак обрезки."""
    # Переносы строк: хвостовой `--` в запросе кончается на них, а не съедает
    # `) AS _q LIMIT` однострочной обёртки.
    return f"SELECT * FROM (\n{statement}\n) AS _q LIMIT {cap + 1}"


def _cut(masked: str) -> str:
    return masked if len(masked) <= MAX_CELL_CHARS else masked[:MAX_CELL_CHARS] + "…"


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict | list):
        return _cut(str(redact_tree(value))) if len(str(value)) > MAX_CELL_CHARS else value
    if isinstance(value, bytes | memoryview):
        return f"<{len(bytes(value))} bytes>"
    text = str(value)
    return text if len(text) <= MAX_CELL_CHARS else _cut(redact_view(text))


async def _enter_read_only(conn: AsyncConnection) -> None:
    # Тесты идут на SQLite, где SET TRANSACTION нет; ограничение там — только
    # разбор. На Postgres (прод и интеграционные тесты) транзакция READ ONLY.
    if conn.dialect.name != "postgresql":
        return
    await conn.exec_driver_sql("SET TRANSACTION READ ONLY")
    await conn.exec_driver_sql(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")


async def run_readonly(sql: str, max_rows: int = MAX_ROWS) -> dict[str, Any]:
    """Выполнить проверенный запрос; не больше `max_rows` строк (потолок MAX_ROWS)."""
    statement = validate_sql(sql)
    cap = max(1, min(max_rows, MAX_ROWS))
    wrapped = limited_sql(statement, cap)
    async with ro_connection() as conn:
        await _enter_read_only(conn)
        result = await conn.exec_driver_sql(wrapped)
        columns = list(result.keys())
        # не больше cap+1 строк в памяти, даже если LIMIT в SQL как-то обойдён
        rows = result.fetchmany(cap + 1)
        await conn.rollback()
    return {
        "columns": columns,
        "rows": await asyncio.to_thread(lambda: [[_cell(v) for v in row] for row in rows[:cap]]),
        "row_count": min(len(rows), cap),
        "truncated": len(rows) > cap,
    }
