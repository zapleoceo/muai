"""Какие операции названы в предложениях и вопросах Финансиста. Только чтение."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from dashboard.console.financier.deps import has_table
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.studio_team import state as st

Row = dict[str, Any]


async def journal() -> list[Row]:
    """Все предложения и вопросы, включая решённые владельцем, от старых к новым."""
    if not await has_table("financier_suggestions"):
        return []
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(select(t.id, t.kind, t.key, t.tx_id, t.status, t.payload).order_by(t.id))
        return [dict(row) for row in found.mappings()]


def named_in(row: Row) -> set[int]:
    """Операции одного предложения: своя, обе половины перевода или вся группа."""
    payload = row["payload"]
    own = set() if row["tx_id"] is None else {row["tx_id"]}
    return own.union(payload.get("tx_ids") or (), (payload.get("similar") or {}).get("tx_ids") or ())


async def waiting_for_owner() -> set[int]:
    """Операции, о которых уже есть открытое предложение или вопрос."""
    return {ident for row in await journal() if row["status"] == "open" for ident in named_in(row)}
