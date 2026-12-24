"""Одно открытое предложение на вид платежа и группу похожих операций (`bank_rule`). Проводки не меняются.

Сначала читается всё нужное, затем одна запись. Недоступный источник прерывает работу до записи: предложения и вопросы
остаются как были.
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import delete, select, update
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    backlog_queue,
    bank_rule,
    cancelled,
    suggestions,
)
from dashboard.console.financier.bank_texts import CANCELLED, recognise
from dashboard.console.financier.deps import Unavailable, has_table
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.studio_team import state as st

CONFIDENCE = 0.9
Row = dict[str, Any]


async def _opened() -> list[Row]:
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(select(t.id, t.kind, t.key, t.tx_id, t.payload).where(
            t.status == "open", t.kind.in_(("question", "explanation"))))
        return [dict(row) for row in found.mappings()]


def _shared(opened: list[Row]) -> set[int]:
    """Операции, которым уже предложен ответ владельца по их группе (`share_answer`)."""
    return {ident for row in opened if row["payload"].get("source") == "owner_answer"
            for ident in row["payload"]["similar"]["tx_ids"]}


async def _groups(refs: set[str], offered: list[Row], opened: list[Row], made: list[Row]) -> dict[str, list[Row]]:
    """Операции по ключам открытых предложений: только те, которых нет в принятых и которые никто не объяснил.

    Операция, для которой предложение больше не действует, остаётся в нём, пока не закончен её обычный разбор
    (`bank_rule.remember` меняет отметку). Так она всё время видна, даже если проход прервался.
    """
    if not offered:
        return {}
    waiting = (await backlog_queue.unexplained(refs) - await bank_rule.accepted()
               - bank_rule.covered(made, "accepted") - _shared(opened))
    refused = bank_rule.refused(made)
    home = {ident: row["key"] for row in made if row["status"] == "open" for ident in row["payload"]["similar"]["tx_ids"]}
    groups: dict[str, list[Row]] = {}
    for tx in offered:
        key = _key(tx["key"], made) if tx["key"] and tx["key"] not in refused else home.get(tx["id"])
        if key and tx["id"] in waiting:
            groups.setdefault(key, []).append(tx)
    return groups


def _named(key: str, found: list[Row]) -> list[Row]:
    """Операции предложения, которые банк называет так и сейчас."""
    return [tx for tx in found if tx["key"] == bank_rule.group_key(key)]


def _key(group: str, made: list[Row]) -> str:
    """Открытое предложение группы, а если его нет, следующее после принятых: они не меняются."""
    same = [row for row in made if bank_rule.group_key(row["key"]) == group]
    current = next((row["key"] for row in same if row["status"] == "open"), None)
    return current or (f"{group}#{len(same) + 1}" if same else group)


async def _links(refs: set[str], groups: dict[str, list[Row]]) -> dict[str, Row] | Unavailable:
    """Исходные покупки для предложений об отмене."""
    links: dict[str, Row] = {}
    for key in groups:
        if key.startswith(f"{bank_rule.PREFIX}{CANCELLED}:") and (named := _named(key, groups[key])):
            found = await cancelled.evidence(refs, named[0]["id"])
            if isinstance(found, Unavailable):
                return found
            links[key] = found
    return links


def _payload(key: str, found: list[Row], made: list[Row], link: Row) -> Row:
    similar = backlog_queue.summary(found)
    named = _named(key, found)
    if not named:  # все ждут обычного разбора: слова предложения прежние
        return {**next(row["payload"] for row in made if row["key"] == key), "similar": similar}
    said = recognise(named[0])
    return {"explanation": said.explanation, "source": bank_rule.REASON, "rule": said.kind,
            **({"note": said.note} if said.note else {}), **link, "similar": similar}


async def _save(offers: dict[str, Row], stale: list[int], narrowed: list[Row]) -> int:
    t = suggestions_table.c
    async with st.atomic(), st._use() as s:
        for row in narrowed:  # вопрос о группе остаётся за операциями, которые банк не назвал
            key = str(row["tx_id"])
            if (await s.execute(select(t.id).where(t.kind == row["kind"], t.key == key, t.id != row["id"]))).first():
                stale.append(row["id"])
                continue
            await s.execute(update(suggestions_table).where(t.id == row["id"], t.status == "open").values(
                key=key, tx_id=row["tx_id"], payload=json.loads(json.dumps(row["payload"], default=str))))
        if stale:
            await s.execute(delete(suggestions_table).where(t.id.in_(stale), t.status == "open"))
        before = set((await s.execute(select(t.key).where(t.kind == "explanation", t.key.in_(list(offers))))).scalars())
        for key, payload in offers.items():
            stmt = suggestions._insert(s).values(
                kind="explanation", key=key, payload=json.loads(json.dumps(payload, default=str)),
                confidence=CONFIDENCE, status="open", created_at=utc_naive_now())
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["kind", "key"], set_={"payload": stmt.excluded.payload}, where=t.status == "open"))
    return len(offers.keys() - before)


async def refresh(refs: set[str]) -> int:
    """Привести предложения к отметкам разбора и снять вопросы об этих операциях. Ответ: сколько предложений новых."""
    named_by_bank = await bank_rule.recognised(refs)
    if named_by_bank is None or not await has_table("financier_suggestions"):
        return 0  # источник недоступен: это не значит, что операций больше нет
    offered = [tx for tx in named_by_bank if tx["mark"].endswith(bank_rule.OFFER)]
    opened, made = await _opened(), await bank_rule.proposals()
    own = [row for row in opened if row["key"].startswith(bank_rule.PREFIX)]
    if not offered and not own:
        return 0
    groups = await _groups(refs, offered, opened, made)
    links = await _links(refs, groups)
    if isinstance(links, Unavailable):
        return 0
    covered = {tx["id"]: tx for key, found in groups.items() for tx in _named(key, found)}
    settled = covered.keys() | bank_rule.covered(made, "accepted")
    stale, narrowed, asked = [row["id"] for row in own if row["key"] not in groups], [], set[str]()
    for row in opened:
        if row["key"] != str(row["tx_id"]):  # общие ответы владельца и предложения других правил
            continue
        shared = row["payload"].get("similar")
        named = next((i for i in (row["tx_id"], *(shared or {}).get("tx_ids", [])) if i in covered), None)
        if named is None:
            continue
        rest = await backlog_queue.similar(refs, covered[named], settled) if shared else None
        if rest is None:
            stale.append(row["id"])
            if shared and (group := account_group(covered[named])):
                asked.add(group)  # без вопроса группа не разобрана: после отказа владельца её нужно спросить заново
        else:
            tx_id = row["tx_id"] if row["tx_id"] in rest["tx_ids"] else rest["tx_ids"][0]
            narrowed.append({**row, "tx_id": tx_id, "payload": {**row["payload"], "similar": rest}})
    created = await _save({key: _payload(key, found, made, links.get(key, {})) for key, found in groups.items()},
                          stale, narrowed)
    await suggestions.forget(sorted(asked))
    return created
