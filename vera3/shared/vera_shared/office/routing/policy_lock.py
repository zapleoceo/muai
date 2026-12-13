"""Одна блокировка политики Офиса: проверка в office_accept против отзыва (Dot room #8917).

Допуски и правила версионируются дописыванием, а новая строка не конфликтует со
строками, которые читает accept. Поэтому их сериализует advisory-блокировка транзакции:
accept держит её разделяемой от перепроверки до commit, запись допуска или правила и
отзыв доступа к проекту берут её исключительной. Отзыв ждёт commit идущего accept,
accept после отзыва видит новую версию. Вне Postgres (SQLite в тестах) — без блокировки."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: постоянный ключ advisory-блокировки политики Офиса (произвольный, уникальный в БД)
POLICY_LOCK_KEY = 7_365_020_401


async def hold_policy(s: AsyncSession, *, exclusive: bool) -> None:
    if s.get_bind().dialect.name != "postgresql":
        return
    fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    await s.execute(text(f"SELECT {fn}(:key)"), {"key": POLICY_LOCK_KEY})
