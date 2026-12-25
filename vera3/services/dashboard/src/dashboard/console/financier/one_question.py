"""Об одних и тех же операциях владельца спрашивают один раз. Проводки и объяснения не меняются.

Вопросы и объяснения модели об операциях одной группы (`account_group`) сходятся в один вопрос обо всех её необъяснённых
операциях. Если объяснение одно и охватывает их все, остаётся оно. Прежние строки закрывает код (`REVISION`), они
остаются в истории, отказом владельца это не считается. Вопрос, закрытый из-за объяснения,
возвращает `pair_questions`, если владелец объяснение отклонил. Операции, на которые владелец ответил или отвечать отказался, в
общий вопрос не входят. Операция с открытым объяснением в вопросе не стоит.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from vera_shared.finance.recipient_name import identifies, numbered

from dashboard.console.financier import backlog_queue, pair_questions, suggestions
from dashboard.console.financier.deps import has_table
from dashboard.console.financier.journal import columns, named_in, refused_in
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.question_text import Operation, question
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.financier.text_groups import PREFIX
from dashboard.console.studio_team import state as st

Row = dict[str, Any]


async def _opened() -> list[Row]:
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(columns().where(
            t.status == "open", t.kind.in_(("question", "explanation")), ~t.key.startswith(PREFIX)).order_by(t.id))
        return [dict(row) for row in found.mappings()]


def _joins(row: Row, tx: Row | None) -> bool:
    """Сходится ли строка в общий вопрос: вопрос или объяснение модели о названном продавце.

    Объяснения по плану, правилу, тексту банка и общему ответу опираются на данные, а при номере карты вместо имени
    объяснение относится к одной операции."""
    return tx is not None and (row["kind"] == "question" or (
        row["key"] == str(tx["id"]) and "source" not in row["payload"] and identifies(tx["counterparty_raw"])))


def _named(rows: list[Row]) -> set[int]:
    return {ident for row in rows for ident in named_in(row)}


async def _merge(refs: set[str], rows: list[Row], members: dict[int, Row], gone: set[int], version: str,
                 now: datetime) -> None:
    """`gone` — операции, о которых отвечать отказались или которые остаются в своей строке."""
    first = members[rows[0]["tx_id"]]
    rest, _ = await backlog_queue.remainder(refs, first)
    fresh = {ident for ident in (rest or {}).get("tx_ids", ()) if not members[ident]["known"]}
    # Правило подходит к операции, но вопрос о ней уже открыт: закрывает его только ответ владельца.
    asked = {ident for ident in _named(rows) if ident in members and not members[ident]["explanation"]}
    ids = (fresh | asked) - gone
    if not ids or len(rows) == 1 and (not numbered(first["counterparty_raw"]) or ids <= named_in(rows[0])):
        return
    offers = [row for row in rows if row["kind"] == "explanation"]
    kept = offers[0] if len(offers) == 1 and ids <= named_in(offers[0]) else None
    async with st._use() as s:
        if not kept and not await pair_questions.askable(s, ids, [row["id"] for row in rows]):
            return
    for row in rows:
        if row is not kept:  # владелец отклонит объяснение: вопрос вернётся (`pair_questions`)
            await pair_questions.revise(row, {}, named_in(row) & ids if kept else set(), now, "offered" if kept else "merged")
    if not kept:
        left = [members[ident] for ident in sorted(ids)]
        async with st._use() as s:
            await pair_questions.ask(s, {"question": _text(left), "source": "group",
                                         "similar": backlog_queue.summary(left)}, sorted(ids), now)
    await suggestions.remember(account_group(first), version, "done")  # новые операции входят сюда без модели


async def _release(refs: set[str], now: datetime) -> None:
    """Операция с открытым объяснением выходит из вопроса. О парах переводов то же решает `pair_questions`, о тексте банка `bank_offers`."""
    rows = await _opened()
    offered = _named([row for row in rows if row["kind"] == "explanation" and not row["key"].startswith(("transfer:", "bank:"))])
    for row in rows:
        if row["kind"] == "question" and (twice := named_in(row) & offered):
            found = await pair_questions.whole(refs, row)
            if found is None:
                continue
            left = {ident: tx for ident, tx in found.items() if ident not in twice}
            async with st._use() as s:
                possible = not left or await pair_questions.askable(s, left, [row["id"]])
            if possible:
                await pair_questions.revise(row, left, twice, now, "offered")


def _text(found: list[Row]) -> str:
    return question(Operation(tx["counterparty_raw"], tx["description"], tx["amount"], tx["currency"],
                              tx["at"].replace(tzinfo=UTC).astimezone(st.TZ).date()) for tx in found)


async def refresh(refs: set[str], version: str, now: datetime) -> None:
    """Повтор без перемен ничего не пишет."""
    if not refs or not await has_table("financier_suggestions"):
        return
    async with st.atomic():  # два прохода не зададут один вопрос дважды
        opened = await _opened()
        if not opened:
            return
        known = await backlog_queue.groups(refs)
        home = {tx["id"]: (group, tx) for group, found in known.items() for tx in found}
        alike: dict[str, list[Row]] = {}
        refused = await refused_in(sorted(_named(opened)))
        gone = set(refused)
        for row in opened:
            group, tx = home.get(row["tx_id"], ("", None))
            named = named_in(row)
            # Операция другого счёта или скрытая в общий вопрос группы не войдёт: такая строка остаётся целиком.
            inside = all(home.get(ident, ("", None))[0] == group for ident in named)
            if inside and _joins(row, tx) and (row["kind"] == "question" or not named & refused):
                alike.setdefault(group, []).append(row)
            else:
                gone |= named
        for group, rows in alike.items():
            await _merge(refs, rows, {tx["id"]: tx for tx in known[group]}, gone, version, now)
        await _release(refs, now)
