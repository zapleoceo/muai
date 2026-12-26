"""Таблицы, без которых Финансист не работает: одна сверка при старте, дальше каталог базы не спрашивают."""
from __future__ import annotations

import logging

from sqlalchemy import inspect
from vera_shared.db.engine import get_session

log = logging.getLogger(__name__)

TABLES = (
    "fin_accounts", "fin_transactions", "fin_balances", "fin_tx_links", "fin_sync_state", "fx_rates", "event_money",
    "fin_plan_items", "fin_explanations", "fin_explain_rules", "fin_auto_journal",
    "financier_runs", "financier_suggestions", "financier_seen", "console_studio_items", "department_runs",
)
_checked = False


class SchemaMissing(RuntimeError):
    """В базе не хватает таблиц: проходы Финансиста не начинаются."""


async def require() -> None:
    """Вызывает цикл перед первым проходом. После успеха базу больше не спрашивает, после ошибки повторит с циклом."""
    global _checked
    if _checked:
        return
    async with get_session() as s:
        present = await (await s.connection()).run_sync(lambda c: set(inspect(c).get_table_names()))
    if missing := [name for name in TABLES if name not in present]:
        log.error("Финансист не запущен: в базе нет таблиц %s, примените миграции", ", ".join(missing))
        raise SchemaMissing(", ".join(missing))
    _checked = True
