"""Предложения, которые разошлись, пока номер карты или общее слово считались получателем.

По правилу из ответа (`owner_rule:<правило>:<операция>`): правило больше не подходит, операция снова идёт в разбор, и он
снимает предложение (`suggestions.rule_offer`). Объяснение модели на всю группу сужается здесь же. Один отказ владельца закрывал такую группу целиком. Теперь объяснение остаётся только своей операции новой ревизией,
прежняя строка закрывается кодом (`REVISION`) и остаётся в истории, остальные операции снова идут в разбор.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Numeric, String, bindparam, cast, select, text, update
from vera_shared.db.engine import get_session
from vera_shared.finance import explain_view
from vera_shared.finance.explain_rules import identifies
from vera_shared.inbox.finance_source import POSTINGS

from dashboard.console.financier import (
    backlog_reads,
    deps_plan,
    review_memory,
    suggestions,
)
from dashboard.console.financier.deps import rows
from dashboard.console.financier.journal import named_in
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
_CONFIRM_FROM = (" FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
                 " JOIN fin_explain_rules r ON r.id = :rule")
_CONFIRM_WHERE = (
    f" WHERE t.id = :tx AND a.provider_ref IN :refs AND ({explain_view.OWNER_ANSWER})"
    f" AND t.op_type IN ({', '.join(map(repr, sorted(POSTINGS)))}) AND COALESCE(trim(t.counterparty_raw), '') <> ''"
    " AND r.version = :version AND r.source_ref = :answer AND r.explanation = :words"
    " AND NOT r.archived AND r.revoked_at IS NULL")
_SNAPSHOT_COLUMNS = ", ".join(f"t.{field}, CAST(t.{field} AS TEXT) AS saved_{field}" for field in _SNAPSHOT)
_UNCHANGED = " AND ".join(f"CAST(t.{field} AS TEXT) IS NOT DISTINCT FROM :saved_{field}" for field in _SNAPSHOT)


async def _confirmation_scope(s: Any) -> str:
    """Only the original owner answer, and only while it is still the one the feed shows."""
    available = explain_view.enabled() and await explain_view.storage_available(s)
    return (_CONFIRM_FROM + explain_view.explanation_join(available) + _CONFIRM_WHERE
            + (" AND e.tx_id IS NULL" if available else ""))


def _confirmation_params(rule: Any, tx_id: int, refs: set[str]) -> Row:
    return {"rule": rule.id, "version": rule.version, "answer": rule.source_ref,
            "tx": tx_id, "refs": sorted(refs), "words": rule.explanation}


async def _snapshot(s: Any, scope: str, guard: Row, *, lock: bool = False) -> Row | None:
    locked = " FOR SHARE OF t, a, r" if lock and s.bind.dialect.name == "postgresql" else ""
    stmt = text(f"SELECT {_SNAPSHOT_COLUMNS}{scope}{locked}").bindparams(
        bindparam("refs", expanding=True)).columns(
            at=DateTime(timezone=True), amount=Numeric(38, 8), explained_at=DateTime())
    return next(iter(rows(await s.execute(stmt, guard))), None)


def operation_mark(tx: Row) -> str:
    """Отпечаток операции, как её видел владелец: счёт, сумма, содержание и ответ с моментом."""
    return suggestions.fingerprint(*(tx[name] for name in _SNAPSHOT))


def _same_explanation(answer: object, proposed: str) -> bool:
    if not isinstance(answer, str) or not proposed:
        return False
    return answer == proposed or any(
        answer.startswith(proposed + separator) and answer[len(proposed + separator):].strip()
        for separator in (": ", " — "))


async def _applied(row: Row, refs: set[str]) -> tuple[Any, Row] | None:
    """Правило и операция, если предложение уже исполнено именно им: иначе None.

    Нужны все связи сразу, нечёткого сравнения слов нет: ключ `owner_rule:<правило>:<операция>` и состав предложения
    называют одно и то же правило и одну операцию; правило действует, его версия и ответ-источник те, что в
    предложении; операция в личном контуре и её ответ записан владельцем. Правило подходит той же операции,
    а ответ повторяет его формулировку целиком, при необходимости с уточнением после явного разделителя.
    """
    parts = row["key"].split(":")
    payload = row["payload"]
    if (row["kind"] != "explanation" or row["tx_id"] is None or not refs or len(parts) != 3
            or f"{parts[0]}:" != suggestions.RULE_PREFIX or not parts[1].isdigit() or parts[2] != str(row["tx_id"])
            or payload.get("source") != "owner_rule" or payload.get("rule_id") != int(parts[1])
            or named_in(row) != {row["tx_id"]}):
        return None
    rule = next((one for one in await deps_plan.owner_rules() if one.id == int(parts[1])), None)
    if (rule is None or not rule.source_ref or payload.get("version") != rule.version
            or payload.get("explanation") != rule.explanation
            or payload.get("answer") != rule.source_ref):
        return None
    async with get_session() as s:
        scope = await _confirmation_scope(s)
        tx = await _snapshot(s, scope, _confirmation_params(rule, row["tx_id"], refs))
    if (tx is None or not _same_explanation(tx["explanation"], rule.explanation)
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
        found = (await s.execute(select(suggestions_table, cast(t.payload, String).label("saved_payload")).where(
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
        guard = _confirmation_params(rule, tx["id"], refs)
        scope = await _confirmation_scope(s)
        snapshot = await _snapshot(s, scope, guard, lock=True)
        if snapshot is None or operation_mark(snapshot) != operation or rule not in await deps_plan.owner_rules():
            raise suggestions.Changed(suggestion_id)
        saved = {f"saved_{field}": snapshot[f"saved_{field}"] for field in _SNAPSHOT}
        same_operation = text(f"EXISTS (SELECT 1{scope} AND {_UNCHANGED})").bindparams(
            bindparam("refs", expanding=True), **guard, **saved)
        done = await s.execute(update(suggestions_table).where(
            t.id == suggestion_id, t.status == "open", t.kind == row["kind"], t.key == row["key"],
            t.tx_id == row["tx_id"], t.target_id.is_not_distinct_from(row["target_id"]),
            cast(t.payload, String) == row["saved_payload"], same_operation,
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
