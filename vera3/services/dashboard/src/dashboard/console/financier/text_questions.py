"""Один вопрос на группу операций без контрагента (`text_groups`). Модель не нужна, проводки не меняются.

Всё, что уже названо в другом предложении, объяснено или ждёт разбора, в вопрос не входит. Решённые владельцем
строки не меняются и не создаются снова.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select

from dashboard.console.financier import backlog_queue, bank_rule, flag, suggestions
from dashboard.console.financier.deps import has_table
from dashboard.console.financier.journal import journal, named_in
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.financier.text_groups import (
    PREFIX,
    grouped,
    names_payee,
    payee_key,
    question,
    without_merchant,
    wording,
)
from dashboard.console.studio_team import state as st

NEW_QUESTIONS = 5  # новых вопросов за проход, остальные задаст следующий
Row = dict[str, Any]


async def settles(tx: Row) -> bool:
    """Модель не нужна: магазина нет вовсе или о таком получателе владельца уже спросили."""
    if not flag.backlog_enabled() or not wording(tx) or not await has_table("financier_suggestions"):
        return False
    if without_merchant(tx):
        return True
    t = suggestions_table.c
    async with st._use() as s:
        return (await s.execute(select(t.id).where(t.key.startswith(payee_key(tx))).limit(1))).first() is not None


def _mine(row: Row) -> bool:
    return row["key"].startswith(PREFIX)


def _settled(rows: list[Row]) -> set[int]:
    """Операции из чужих предложений, из принятых и из вопросов, на которые владелец отвечать отказался."""
    return {ident for row in rows
            if (row["status"] != "open" or not _mine(row)) and (row["status"] != "rejected" or row["kind"] == "question")
            for ident in named_in(row)}


async def _askable(refs: set[str], version: str, now: datetime, rows: list[Row],
                   paired: Iterable[int]) -> tuple[list[Row], set[int]]:
    """Операции без контрагента, которых банк не назвал сам, и номера тех, о которых можно спрашивать."""
    refused = bank_rule.refused(await bank_rule.proposals())
    found = [tx for tx in await backlog_queue.operations(refs, named=False)
             if (key := bank_rule.key_of(tx)) is None or key in refused]
    closed = _settled(rows) | await bank_rule.accepted()
    asked = {ident for row in rows if _mine(row) and row["status"] == "open" for ident in named_in(row)}
    due = set(await backlog_queue.due(refs, version, now, fresh=now.replace(tzinfo=UTC), limit=100_000, paired=paired))
    # Операция уже заданного вопроса остаётся в нём и на время повторного разбора.
    return found, {tx["id"] for tx in found if not tx["known"] and tx["id"] not in closed
                   and (tx["id"] in asked or tx["outcome"] == "done" and tx["id"] not in due)}


async def _share(alike: dict[str, list[Row]], free: set[int], rows: list[Row]) -> set[str]:
    """Ответ владельца по одной операции предлагается остальным, только если текст банка называет получателя.

    Покупки без магазина с одной суммой могли быть в разных местах: ответ касается одной операции, остальные остаются
    в вопросе. Ответ функции: группы, где вопрос не нужен.
    """
    answers = {}
    for group, found in alike.items():
        if names_payee(found[0]) and (given := [tx for tx in found if tx["explanation"]]):
            last = max(given, key=lambda tx: (tx["explained_at"] or datetime.min, tx["id"]))
            answers[group] = suggestions.GroupAnswer(last["id"], last["explanation"], [tx["id"] for tx in found],
                                                     backlog_queue.summary([tx for tx in found if tx["id"] in free]))
    keys = {group: suggestions.answer_key(group, answer.explanation) for group, answer in answers.items()}
    rejected = await suggestions.rejections(list(keys.values()))
    for group, answer in answers.items():
        await suggestions.share_answer(group, replace(answer, rejected_at=rejected.get(keys[group])))
    for row in rows:  # ответа больше нет или группа изменилась
        if _mine(row) and (row["kind"], row["status"]) == ("explanation", "open") and row["key"].rpartition(":")[0] not in keys:
            await suggestions.withdraw("explanation", row["key"])
    return {group for group, key in keys.items() if key not in rejected}


def _wanted(alike: dict[str, list[Row]], mixed: dict[str, list[Row]], free: set[int], rows: list[Row]) -> dict[str, Row]:
    """Вопросы, которые должны быть открыты сейчас."""
    decided = [row["key"] for row in rows if _mine(row) and row["kind"] == "question" and row["status"] != "open"]
    wanted: dict[str, Row] = {}
    for group, found in alike.items():
        asked = [tx for tx in found if tx["id"] in free]
        if asked and group not in decided:
            # `similar` означает, что ответ относится ко всем; иначе вопрос только перечисляет операции
            same = {"similar": backlog_queue.summary(asked)} if names_payee(asked[0]) else {"tx_ids": [tx["id"] for tx in asked]}
            wanted[group] = {"tx_id": asked[0]["id"], "payload": {
                "question": question(asked), "source": "text_group", **same}}
    for group, found in mixed.items():
        asked = [tx for tx in found if tx["id"] in free]
        before = sum(key.partition("#")[0] == group for key in decided)
        if asked:  # отказ отвечать о прежних покупках новых не касается: у них свой номер вопроса
            wanted[f"{group}#{before + 1}" if before else group] = {"tx_id": asked[0]["id"], "payload": {
                "question": question(asked, mixed=True), "source": "text_mixed", "tx_ids": [tx["id"] for tx in asked]}}
    return wanted


async def _save(wanted: dict[str, Row], opened: set[str], now: datetime) -> int:
    t = suggestions_table.c
    fresh = sorted(wanted.keys() - opened, key=lambda key: wanted[key]["tx_id"])[:NEW_QUESTIONS]
    async with st._use() as s:
        if stale := opened - wanted.keys():
            await s.execute(delete(suggestions_table).where(
                t.kind == "question", t.key.in_(sorted(stale)), t.status == "open"))
        for key in [*sorted(opened & wanted.keys()), *fresh]:
            row = wanted[key]
            payload = json.loads(json.dumps(row["payload"], default=str))
            stmt = suggestions._insert(s).values(kind="question", key=key, tx_id=row["tx_id"], payload=payload,
                                                 status="open", created_at=now)
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["kind", "key"], set_={"payload": stmt.excluded.payload, "tx_id": stmt.excluded.tx_id},
                where=t.status == "open"))
    return len(fresh)


async def refresh(refs: set[str], version: str, now: datetime, paired: Iterable[int] = ()) -> int:
    """Привести вопросы к нынешним операциям. `paired` ждут разбора пары. Ответ: сколько вопросов новых."""
    if not refs or not await has_table("financier_suggestions"):
        return 0
    rows = await journal()
    found, free = await _askable(refs, version, now, rows, paired)
    alike, mixed = grouped(found)
    answered = await _share(alike, free, rows)
    wanted = _wanted({group: txs for group, txs in alike.items() if group not in answered}, mixed, free, rows)
    return await _save(wanted, {row["key"] for row in rows
                                if _mine(row) and row["kind"] == "question" and row["status"] == "open"}, now)
