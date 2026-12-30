"""Пустые таблицы включённой ленты и правил для вымышленных банковских счетов."""
from sqlalchemy import text
from test_finance_auto_rules import DDL as RULES_DDL
from test_finance_auto_rules import M139
from test_finance_feed import DDL
from vera_shared.db.engine import get_session


async def empty_feed() -> None:
    # Первые две таблицы правил — сокращённые копии счетов и операций ленты.
    async with get_session() as db:
        for statement in (*DDL, *RULES_DDL[2:], *M139):
            await db.execute(text(statement))
