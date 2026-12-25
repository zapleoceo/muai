"""Какие операции названы в предложениях и вопросах Финансиста. Только чтение."""
from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, bindparam, or_, select, text

from dashboard.console.financier.deps import has_table
from dashboard.console.financier.tables import CLOSED, decision, suggestions_table
from dashboard.console.studio_team import state as st

Row = dict[str, Any]
_NAMED = {
    "postgresql": "EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                  "coalesce(financier_suggestions.payload -> 'tx_ids', CAST('[]' AS jsonb))"
                  " || coalesce(financier_suggestions.payload #> '{similar,tx_ids}', CAST('[]' AS jsonb))) AS x(ident)"
                  " WHERE CAST(x.ident AS bigint) IN :named)",
    "sqlite": "(EXISTS (SELECT 1 FROM json_each(financier_suggestions.payload, '$.tx_ids') x WHERE x.value IN :named)"
              " OR EXISTS (SELECT 1 FROM json_each(financier_suggestions.payload, '$.similar.tx_ids') y WHERE y.value IN :named))",
}


def columns() -> Any:
    """Поля предложения, которые нужны коду без решения владельца."""
    t = suggestions_table.c
    return select(t.id, t.kind, t.key, t.tx_id, decision().label("status"), t.payload)


async def naming(ids: list[int]) -> list[Row]:
    """Предложения и вопросы, где названа хотя бы одна из операций, кроме прежних ревизий."""
    if not ids or not await has_table("financier_suggestions"):
        return []
    t = suggestions_table.c
    async with st._use() as s:
        named = text(_NAMED[s.bind.dialect.name]).bindparams(
            bindparam("named", ids, type_=BigInteger(), expanding=True, literal_execute=True))
        found = await s.execute(columns().where(
            decision() != CLOSED, or_(t.tx_id.in_(ids), named)).order_by(t.id))
        return [dict(row) for row in found.mappings()]


def named_in(row: Row) -> set[int]:
    """Операции одного предложения: своя, обе половины перевода или вся группа."""
    payload = row["payload"]
    own = set() if row["tx_id"] is None else {row["tx_id"]}
    return own.union(payload.get("tx_ids") or (), (payload.get("similar") or {}).get("tx_ids") or ())


async def refused_in(ids: list[int]) -> set[int]:
    """О каких операциях владелец отказался отвечать. На другие операции той же группы отказ не действует."""
    return {ident for row in await naming(ids) if (row["kind"], row["status"]) == ("question", "rejected")
            for ident in named_in(row)}


async def explained_alone(ids: list[int]) -> set[int]:
    """У каких операций уже есть своё объяснение модели, каким бы ни было решение владельца о нём."""
    return {row["tx_id"] for row in await naming(ids)
            if row["kind"] == "explanation" and row["tx_id"] in ids and row["key"] == str(row["tx_id"])}


async def declined(ids: list[int]) -> set[int]:
    """Для каких операций владелец отклонил объяснение модели."""
    return {ident for row in await naming(ids) if (row["kind"], row["status"]) == ("explanation", "rejected")
            and row["key"] == str(row["tx_id"]) for ident in named_in(row)}


async def offered(ids: list[int]) -> set[int]:
    """Для каких операций открыто объяснение. О тексте банка (`bank:`) решает `bank_offers`."""
    return {ident for row in await naming(ids) if (row["kind"], row["status"]) == ("explanation", "open")
            and not row["key"].startswith("bank:") for ident in named_in(row)}


async def in_pairs(ids: list[int], *statuses: str) -> set[int]:
    """Какие из операций названы в открытом или принятом предложении перевода: о них отдельно не спрашивают."""
    return {ident for row in await naming(ids) if row["key"].startswith("transfer:")
            and row["status"] in (statuses or ("open", "accepted")) for ident in named_in(row)}


async def waiting_for_owner() -> set[int]:
    """Операции, о которых уже есть открытое предложение или вопрос."""
    if not await has_table("financier_suggestions"):
        return set()
    async with st._use() as s:
        found = await s.execute(columns().where(suggestions_table.c.status == "open"))
        return {ident for row in found.mappings() for ident in named_in(dict(row))}
