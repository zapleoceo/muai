"""Адаптеры Финансиста к соседним частям. Каждый — маленькая функция; части приезжают в любом порядке.

Нет таблицы или модуля зависимости на master — адаптер возвращает `Unavailable(часть)`, а не падает
и не выдумывает данные. Личный контур — только счета из `refs` (vera_shared.finance.scope).

  V2 — event_money (миграция 098)          F7 — обязательства и план (миграция 101, PR #311)
  F5 — объяснения операций (106, #312)     H2 — широкий промпт agent_runtime (104, feat/h2-*)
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

NOT_YET = "not available yet"
PRINCIPAL = "server-financier"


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

async def money_near(amount: Decimal, currency: str | None, at: datetime, days: int = 3,
                     limit: int = 10) -> list[dict[str, Any]] | Unavailable:
    """События с той же суммой и валютой рядом по времени — кандидаты в основание операции."""
    if not await has_table("event_money"):
        return Unavailable("V2")
    if not currency:
        return []
    at = naive(at)
    async with get_session() as s:
        return rows(await s.execute(text(
            "SELECT event_id, amount, currency, occurred_at, origin, excerpt FROM event_money"
            " WHERE amount = :amount AND upper(currency) = :currency AND occurred_at BETWEEN :lo AND :hi"
            " ORDER BY occurred_at DESC LIMIT :limit").bindparams(bindparam("amount", type_=Numeric(20, 2))),
            {"amount": abs(amount), "currency": currency.upper(), "lo": at - timedelta(days=days),
             "hi": at + timedelta(days=days), "limit": limit}))


# --- H2: широкий промпт (agent_runtime) -------------------------------------------------------

def prompt_runtime() -> ModuleType | None:
    return module("vera_shared.agent_runtime.prompt")
