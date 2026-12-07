"""Значения `events.account`, совпавшие со словами запроса.

Различных account на проде полтора десятка (08.12.2026: 14 на 555 тыс.
событий), поэтому подстроку ищем в Python по их списку, а в SQL уходит
точное `account IN (…)` — индексируемое (см. `retrieval_filters.account_clause`).
Список берётся рекурсивным «прыжком» по ix_events_account — одна проба индекса
на значение, ~10 мс; кэш не нужен и не устаревает.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_DISTINCT_ACCOUNTS = text("""
    WITH RECURSIVE a AS (
        SELECT min(account) AS v FROM events
        UNION ALL
        SELECT (SELECT min(account) FROM events WHERE account > a.v)
        FROM a WHERE a.v IS NOT NULL
    )
    SELECT v FROM a WHERE v IS NOT NULL
""")


def matching_accounts(accounts: list[str], words: list[str]) -> list[str]:
    """Account, содержащие любое из слов без учёта регистра — как прежний ILIKE '%w%'."""
    needles = [w.lower() for w in words if w]
    return [a for a in accounts if any(n in a.lower() for n in needles)]


async def fetch_matching_accounts(s: AsyncSession, words: list[str]) -> list[str]:
    if not words:
        return []
    rows = (await s.execute(_DISTINCT_ACCOUNTS)).all()
    return matching_accounts([r[0] for r in rows], words)
