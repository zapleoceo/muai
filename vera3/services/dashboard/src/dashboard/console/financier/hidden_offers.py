"""Предложения, которые разошлись, пока номер карты или общее слово считались получателем.

По правилу из ответа (`owner_rule:<правило>:<операция>`): правило больше не подходит, операция снова идёт в разбор, и он
снимает предложение (`suggestions.rule_offer`). Объяснение модели на всю группу сужается здесь же. Один отказ владельца закрывал такую группу целиком. Теперь объяснение остаётся только своей операции новой ревизией,
прежняя строка закрывается кодом (`REVISION`) и остаётся в истории, остальные операции снова идут в разбор.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, select, text, update
from vera_shared.db.engine import get_session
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


APPLIED_BY = "owner:applied"
_SNAPSHOT = ("id", "account_id", "at", "amount", "currency", "counterparty_raw", "description", "op_type",
             "explained_at", "explanation")
_LIVE_RULE = text(
    "EXISTS (SELECT 1 FROM fin_explain_rules r WHERE r.id = :rule AND r.version = :version AND r.source_ref = :answer"
    " AND NOT r.archived AND r.revoked_at IS NULL)")
_SAME_OPERATION = text(
    "EXISTS (SELECT 1 FROM fin_transactions x WHERE x.id = :tx AND x.account_id = :account AND x.status = 'explained'"
    " AND x.explained_by = 'owner' AND x.explanation = :words AND COALESCE(x.counterparty_raw, '') = :payee"
    " AND COALESCE(x.description, '') = :text)")


def operation_mark(tx: Row) -> str:
    """Отпечаток операции, как её видел владелец: счёт, сумма, содержание и ответ с моментом."""
    return suggestions.fingerprint(*(tx[name] for name in _SNAPSHOT))


async def _applied(row: Row, refs: set[str]) -> tuple[Any, Row] | None:
    """Правило и операция, если предложение уже исполнено именно им: иначе None.

    Нужны все связи сразу, нечёткого сравнения слов нет: ключ `owner_rule:<правило>:<операция>` и состав предложения
    называют одно и то же правило и одну операцию; правило действует, его версия и ответ-источник те, что в
    предложении; операция в личном контуре, её ответ записан владельцем (а не кодом) и совпадает с предложенным
    слово в слово; правило всё ещё подходит операции.
    """
    parts = row["key"].split(":")
    payload = row["payload"]
    if (row["kind"] != "explanation" or row["tx_id"] is None or not refs or len(parts) != 3
            or f"{parts[0]}:" != suggestions.RULE_PREFIX or not parts[1].isdigit() or parts[2] != str(row["tx_id"])
            or payload.get("source") != "owner_rule" or payload.get("rule_id") != int(parts[1])):
        return None
    rule = next((one for one in await deps_plan.owner_rules() if one.id == int(parts[1])), None)
    if (rule is None or not rule.source_ref or payload.get("version") != rule.version
            or payload.get("answer") != rule.source_ref):
        return None
    tx = next(iter(await backlog_reads.operations(refs, named=True, only=[row["tx_id"]])), None)
    if (tx is None or not isinstance(tx["explanation"], str) or tx["explanation"] != payload.get("explanation")
            or deps_plan.by_rules(tx, [rule], await deps_plan.revoked_rules()) is None):
        return None
    return rule, tx


async def applied_marks(rows: list[Row], refs: set[str]) -> dict[int, str]:
    """Для открытых предложений по правилу, уже исполненных владельцем: номер строки и отпечаток операции."""
    marks: dict[int, str] = {}
    for row in rows:
        if row["key"].startswith(suggestions.RULE_PREFIX) and (found := await _applied(row, refs)) is not None:
            marks[row["id"]] = operation_mark(found[1])
    return marks


async def confirm_applied(suggestion_id: int, refs: set[str], *, seen: str, operation: str, now: datetime) -> bool:
    """Явное подтверждение владельца: предложение уже применено, закрыть его как принятое.

    Строка блокируется, и под блокировкой сверяются отпечаток предложения (`seen`), отпечаток операции (`operation`) и
    все связи `_applied`. Сам UPDATE ещё раз проверяет статус строки, действующее правило той же версии и ту же
    операцию с ответом владельца, поэтому гонка с отзывом правила или правкой операции ничего не закроет.
    Запись и правило не отменяются, проводок и журнала это не касается. False — нет открытого предложения
    (повтор или уже решено); `Changed` — строка или операция стали другими, ничего не изменено.
    """
    t = suggestions_table.c
    async with get_session() as s:
        found = (await s.execute(select(suggestions_table).where(
            t.id == suggestion_id, t.status == "open").with_for_update())).mappings().first()
        if found is None:
            return False
        row = dict(found)
        if suggestions.content_mark(row) != seen:
            raise suggestions.Changed(suggestion_id)
        applied = await _applied(row, refs)
        if applied is None or operation_mark(applied[1]) != operation:
            raise suggestions.Changed(suggestion_id)
        rule, tx = applied
        guard = {"rule": rule.id, "version": rule.version, "answer": rule.source_ref, "tx": tx["id"],
                 "account": tx["account_id"], "words": tx["explanation"], "payee": tx["counterparty_raw"] or "",
                 "text": tx["description"] or ""}
        rule_guard = _LIVE_RULE.bindparams(**{k: guard[k] for k in ("rule", "version", "answer")})
        same_operation = _SAME_OPERATION.bindparams(**{k: guard[k] for k in ("tx", "account", "words", "payee", "text")})
        done = await s.execute(update(suggestions_table).where(
            t.id == suggestion_id, t.status == "open", rule_guard, same_operation
        ).values(status="accepted", decided_at=now, decided_by=APPLIED_BY))
        if done.rowcount != 1:
            raise suggestions.Changed(suggestion_id)
        await s.commit()
    return True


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
