"""Предложения, которые разошлись, пока номер карты или общее слово считались получателем.

По правилу из ответа (`owner_rule:<правило>:<операция>`): правило больше не подходит, операция снова идёт в разбор, и он
снимает предложение (`suggestions.rule_offer`). Объяснение модели на всю группу сужается здесь же. Один отказ владельца закрывал такую группу целиком. Теперь объяснение остаётся только своей операции новой ревизией,
прежняя строка закрывается кодом (`REVISION`) и остаётся в истории, остальные операции снова идут в разбор.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, select, update
from vera_shared.finance import explain_view
from vera_shared.finance.explain_rules import identifies

from dashboard.console.financier import (
    backlog_reads,
    deps_plan,
    review_memory,
    suggestions,
)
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
             for tx in await backlog_reads.operations(refs, named=True, only=[row["tx_id"] for row in rows])}
    for row in rows:
        if row["tx_id"] not in named or identifies(named[row["tx_id"]]):
            continue
        async with st.atomic(), st._use() as s:
            if await _narrow(s, row, now):
                rest = set(row["payload"]["similar"]["tx_ids"]) - {row["tx_id"]}
                await review_memory.forget([f"tx:{ident}" for ident in sorted(rest)])


async def _by_rule() -> dict[int, set[int]]:
    """Открытые предложения по правилам: операция и номера правил."""
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(select(t.tx_id, t.key).where(
            t.kind == "explanation", t.status == "open", t.tx_id.is_not(None),
            t.key.startswith(suggestions.RULE_PREFIX, autoescape=True)))
        offered: dict[int, set[int]] = {}
        for tx_id, key in found:
            offered.setdefault(tx_id, set()).add(int(key.split(":")[1]))
    return offered


APPLIED_BY = "financier:applied"


def _same_words(left: Any, right: Any) -> bool:
    return isinstance(left, str) and isinstance(right, str) and " ".join(left.split()) == " ".join(right.split())


async def settle_applied(refs: set[str], now: datetime) -> int:
    """Закрыть как принятые открытые предложения по правилу владельца, которые уже исполнены.

    Операцию объяснили штатно (лента, `finance/feed/{tx}/classify`) теми же словами, что и в предложении, правило
    действует в той же версии и всё ещё подходит операции. Строка получает `accepted`, а не `rejected`: запись и правило
    не отменяются (`reject` для таких ключей снял бы запись), повторный проход ничего не находит, а `suggest` с тем же
    ключом нового предложения не создаёт. Другая операция, другие слова, другая версия, иной контур — предложение
    остаётся открытым: решает владелец. Ответ: сколько предложений закрыто.
    """
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(select(t.id, t.key, t.tx_id, t.payload).where(
            t.kind == "explanation", t.status == "open", t.tx_id.is_not(None),
            t.key.startswith(suggestions.RULE_PREFIX, autoescape=True)).order_by(t.id))
        rows = [dict(row) for row in found.mappings()]
    if not rows or not refs:
        return 0
    ids = sorted({row["tx_id"] for row in rows})
    actual = await explain_view.visible_explanations(ids, refs)
    live = {rule.id: rule for rule in await deps_plan.owner_rules()}
    revoked = await deps_plan.revoked_rules()
    undone = {tx_id for tx_id, _ in await deps_plan.undone_rules(ids)}
    operations = {tx["id"]: tx for tx in await backlog_reads.operations(refs, named=True, only=ids)}
    closed = 0
    for row in rows:
        _, rule_id, tx_id = (row["key"].split(":") + ["", ""])[:3]
        rule = live.get(int(rule_id)) if rule_id.isdigit() else None
        done, tx = actual.get(row["tx_id"]), operations.get(row["tx_id"])
        if (rule is None or tx is None or done is None or done["status"] != "explained" or tx_id != str(row["tx_id"])
                or row["tx_id"] in undone or row["payload"].get("version") != rule.version
                or not _same_words(done["explanation"], row["payload"].get("explanation"))
                or deps_plan.by_rules(tx, [rule], revoked) is None):
            continue
        async with st.atomic(), st._use() as s:
            closed += (await s.execute(update(suggestions_table).where(t.id == row["id"], t.status == "open").values(
                status="accepted", decided_at=now, decided_by=APPLIED_BY))).rowcount
    return closed


async def recheck_rules(refs: set[str]) -> None:
    """Вернуть в разбор операции, к которым действующее правило их предложения уже не подходит.

    Отозванные и заменённые правила возвращает сама очередь. После разбора предложения нет, и повтор ничего не находит.
    """
    offered = await _by_rule()
    if not offered:
        return
    live = {rule.id: rule for rule in await deps_plan.owner_rules()}
    stale = []
    for tx in await backlog_reads.operations(refs, named=True, only=offered):
        rules = [live[ident] for ident in offered[tx["id"]] if ident in live]
        # Незаконченный разбор сам остаётся в очереди, его счётчик сбоев не сбрасывается.
        if tx["outcome"] == "done" and any(deps_plan.by_rules(tx, [rule]) is None for rule in rules):
            stale.append(f"tx:{tx['id']}")
    await review_memory.forget(stale)
