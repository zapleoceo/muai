"""Прежнее объяснение модели, данное сразу всей группе с номером карты или общим словом вместо получателя.

Один отказ владельца закрывал такую группу целиком. Теперь объяснение остаётся только своей операции новой ревизией,
прежняя строка закрывается кодом (`REVISION`) и остаётся в истории, остальные операции снова идут в разбор.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, select, update
from vera_shared.finance.explain_rules import identifies

from dashboard.console.financier import backlog_queue, suggestions
from dashboard.console.financier.pair_questions import PAST
from dashboard.console.financier.tables import REVISION, suggestions_table
from dashboard.console.studio_team import state as st

Row = dict[str, Any]


async def _shared() -> list[Row]:
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(select(t.id, t.key, t.tx_id, t.payload, t.confidence).where(
            t.kind == "explanation", t.status == "open", t.key == cast(t.tx_id, String)).order_by(t.id))
        return [dict(row) for row in found.mappings() if "similar" in row["payload"]]


async def _narrow(s: Any, row: Row, now: datetime) -> bool:
    """False: владелец успел решить сам, его решение не меняется."""
    t = suggestions_table.c
    closed = {"at": now.isoformat(), "reason": "revision", "next": row["key"]}
    if not (await s.execute(update(suggestions_table).where(t.id == row["id"], t.status == "open").values(
            key=f"{PAST}{row['id']}:{row['key']}", status="rejected", decided_by=REVISION, decided_at=now,
            payload={**row["payload"], "closed": closed}))).rowcount:
        return False
    await s.execute(suggestions._insert(s).values(
        kind="explanation", key=row["key"], tx_id=row["tx_id"], confidence=row["confidence"], status="open", created_at=now,
        payload={k: v for k, v in row["payload"].items() if k != "similar"}))
    return True


async def narrow(refs: set[str], now: datetime) -> None:
    """Сузить такие объяснения до своей операции. Повтор ничего не находит."""
    rows = await _shared()
    if not rows:
        return
    named = {tx["id"]: tx["counterparty_raw"]
             for tx in await backlog_queue.operations(refs, named=True, only=[row["tx_id"] for row in rows])}
    for row in rows:
        if row["tx_id"] not in named or identifies(named[row["tx_id"]]):
            continue
        async with st.atomic(), st._use() as s:
            if await _narrow(s, row, now):
                rest = set(row["payload"]["similar"]["tx_ids"]) - {row["tx_id"]}
                await suggestions.forget([f"tx:{ident}" for ident in sorted(rest)])
