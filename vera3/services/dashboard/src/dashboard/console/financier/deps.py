"""Адаптеры Финансиста к соседним частям. Каждый — маленькая функция; части приезжают в любом порядке.

Нет таблицы или модуля зависимости на master — адаптер возвращает `Unavailable(часть)`, а не падает
и не выдумывает данные. Адаптеры только читают: Финансист предлагает, а не пишет денежные факты.
Личный контур — только счета из `refs` (vera_shared.finance.scope).

  V2 — event_money (миграция 098)          F7 — обязательства и план (миграция 101, PR #311)
  F5 — правила объяснений explain_rules (#312), правила владельца fin_explain_rules (106, #322)
  H2 — широкий промпт agent_runtime (104, feat/h2-*)  D3 — чеки в fin_tx_links (#328)
  V1 — /context/* brain-search (HTTP)      F1 — fin_transactions, fin_balances, fin_tx_links (094)
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any

from sqlalchemy import Numeric, bindparam, inspect, text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.projects.source_identity import (
    sepay_sender_sql,
    veranda_mail_pattern,
    veranda_mail_sql,
)

NOT_YET = "not available yet"


@dataclass(frozen=True)
class Unavailable:
    """Зависимость ещё не на master (или не настроена): честный ответ вместо данных."""

    dep: str
    reason: str = NOT_YET

    def as_dict(self) -> dict[str, Any]:
        return {"available": False, "dep": self.dep, "reason": self.reason}


def module(path: str) -> ModuleType | None:
    try:
        return importlib.import_module(path)
    except ImportError:
        return None


async def has_table(name: str) -> bool:
    async with get_session() as s:
        conn = await s.connection()
        return await conn.run_sync(lambda c: inspect(c).has_table(name))


def naive(at: Any) -> Any:
    if isinstance(at, datetime) and at.tzinfo:
        return at.astimezone(UTC).replace(tzinfo=None)
    return at


def rows(result: Any) -> list[dict[str, Any]]:
    return [{k: naive(v) for k, v in dict(r).items()} for r in result.mappings()]


# --- V2: денежные факты событий (098) ---------------------------------------------------------

def personal_event_sql(session: Any) -> str:
    predicate = veranda_mail_sql("e")
    if session.get_bind().dialect.name == "sqlite":
        predicate = predicate.replace(" ~ ", " REGEXP ")
    return f"({predicate} OR {sepay_sender_sql('e')}) IS NOT TRUE"


async def money_near(amount: Decimal, currency: str | None, at: datetime, tx_id: int | None = None,
                     days: int = 3, limit: int = 10) -> list[dict[str, Any]] | Unavailable:
    """Видимые события с той же суммой и валютой рядом по времени — кандидаты в чек операции.

    Скрытые события не берутся (`not_hidden_sql`). Чек, уже связанный D3 или владельцем с другой
    операцией (`fin_tx_links.kind = 'receipt'`), и пара, которую владелец отклонил (`receipt_rejected`),
    не предлагаются.
    """
    if not await has_table("event_money"):
        return Unavailable("V2")
    if not currency:
        return []
    claims = ""
    if await has_table("fin_tx_links"):
        claims = (" AND NOT EXISTS (SELECT 1 FROM fin_tx_links l WHERE l.event_id = m.event_id AND"
                  " ((l.kind = 'receipt' AND l.tx_id <> :tx) OR (l.kind = 'receipt_rejected' AND l.tx_id = :tx)))")
    at = naive(at)
    async with get_session() as s:
        return rows(await s.execute(text(
            "SELECT m.event_id, m.amount, m.currency, m.occurred_at, m.origin, m.excerpt FROM event_money m"
            f" JOIN events e ON e.id = m.event_id WHERE {not_hidden_sql('e')} AND {personal_event_sql(s)}"
            " AND m.amount = :amount AND upper(m.currency) = :currency AND m.occurred_at BETWEEN :lo AND :hi"
            f"{claims} ORDER BY m.occurred_at DESC LIMIT :limit").bindparams(bindparam("amount", type_=Numeric(20, 2))),
            {"veranda_mail_pattern": veranda_mail_pattern(),
             "amount": abs(amount), "currency": currency.upper(), "lo": at - timedelta(days=days),
             "hi": at + timedelta(days=days), "limit": limit, "tx": tx_id or 0}))


async def linked_receipts(tx_id: int) -> list[dict[str, Any]] | Unavailable:
    """Чеки, уже связанные с этой операцией (`fin_tx_links.kind = 'receipt'`), только видимые события."""
    if not await has_table("event_money") or not await has_table("fin_tx_links"):
        return Unavailable("V2")
    async with get_session() as s:
        return rows(await s.execute(text(
            "SELECT m.event_id, m.amount, m.currency, m.occurred_at, m.origin FROM fin_tx_links l"
            " JOIN event_money m ON m.event_id = l.event_id JOIN events e ON e.id = l.event_id"
            f" WHERE l.tx_id = :tx AND l.kind = 'receipt' AND {not_hidden_sql('e')}"
            f" AND {personal_event_sql(s)} ORDER BY m.event_id"),
            {"tx": tx_id, "veranda_mail_pattern": veranda_mail_pattern()}))


# --- H2: широкий промпт (agent_runtime) -------------------------------------------------------

def prompt_runtime() -> ModuleType | None:
    return module("vera_shared.agent_runtime.prompt")
