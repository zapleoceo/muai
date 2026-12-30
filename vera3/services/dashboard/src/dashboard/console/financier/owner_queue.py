"""Одна очередь вопросов владельцу об операциях. Владелец видит один вопрос, следующий — после ответа.

В очереди стоит каждая операция личных счетов, которую Финансист разобрал и не объяснил, по одному разу. Одинаковые
операции (тот же получатель, вид, направление и валюта) стоят в одном вопросе: ответ на него — правило для всех таких.
Если у Финансиста есть догадка (открытое объяснение в `financier_suggestions`), вопрос звучит «верно ли это».
Строк вопросов в базе нет: очередь собирается при чтении, поэтому её нечем рассинхронизировать.
"""
from __future__ import annotations

import logging
from collections.abc import Hashable
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.finance import explain_questions, feed
from vera_shared.finance.recipient_name import recipient

from dashboard.console.finance import scope
from dashboard.console.financier import backlog_reads, journal, suggestions
from dashboard.console.financier.question_text import Operation, question
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
Row = dict[str, Any]
SHOWN = ("id", "at", "account", "amount", "currency", "sign", "counterparty", "description")


def _same(tx: Row) -> Hashable:
    """Одинаковые операции: их объясняет одно правило из ответа. Без названного получателя операция сама по себе."""
    if not explain_questions.for_next(tx["counterparty_raw"]):
        return tx["id"]
    return recipient(tx["counterparty_raw"]), tx["op_type"], tx["amount"] > 0, (tx["currency"] or "").upper()


async def _askable(refs: set[str], unexplained: dict[int, Row]) -> dict[int, Row]:
    """О каких необъяснённых операциях спрашивать. Единственное место, где вопрос снимается без ответа владельца.

    Операция под правилом из прежнего ответа сюда не доходит: она уже объяснена (`backlog_reads.known_column`).
    Здесь же будут сниматься вопросы, ответ на которые виден из реестра счетов: перевод между своими счетами,
    плательщик с известным счётом. Сейчас снимаются операции, о которых владелец отвечать отказался, и те, на
    которые лента ответа не примет.
    """
    refused = await journal.refused_in(sorted(unexplained))
    shown = await feed.named(refs, unexplained.keys() - refused)
    return {ident: tx for ident, tx in shown.items() if tx["status"] in feed.ANSWERABLE}


def _item(found: list[Row], offer: Row | None = None) -> Row:
    asked = [Operation(tx["counterparty"], tx["description"], Decimal(tx["amount"]), tx["currency"],
                       datetime.fromisoformat(tx["at"]).astimezone(st.TZ).date()) for tx in found]
    guess = offer["payload"].get("explanation") if offer else None
    return {"id": f"tx:{min(tx['id'] for tx in found)}", "text": question(asked, guess),
            "guess": guess, "note": offer["payload"].get("note") if offer else None,
            "offer": {"id": offer["id"], "seen": suggestions.content_mark(offer)} if offer else None,
            "remember": any(tx["future"] for tx in found), "latest": max(tx["at"] for tx in found),
            "operations": [{key: tx[key] for key in SHOWN} for tx in found]}


async def _items(refs: set[str]) -> list[Row]:
    """Все вопросы, свежие операции первыми. Каждая операция стоит в одном вопросе."""
    known = [tx for named in (True, False) for tx in await backlog_reads.operations(refs, named=named)]
    unexplained = {tx["id"]: tx for tx in known if not tx["known"]}
    asked = await _askable(refs, unexplained)
    own, items, taken = {tx["id"] for tx in known}, [], set[int]()
    for row in await suggestions.open_list(None):
        named = journal.named_in(row)
        # Догадка о чужой операции владельцу не показывается; догадка об уже отвеченных операциях не вопрос.
        if (row["kind"] == "explanation" and not row["key"].startswith(suggestions.RULE_PREFIX) and named <= own
                and (found := sorted(named & asked.keys() - taken))):
            taken.update(found)
            items.append(_item([asked[ident] for ident in found], row))
    alike: dict[Hashable, list[Row]] = {}
    for ident in sorted(asked.keys() - taken):
        if unexplained[ident]["outcome"] == "done":  # пока разбор не закончен, Финансист ещё может ответить сам
            alike.setdefault(_same(unexplained[ident]), []).append(asked[ident])
    items += [_item(found) for found in alike.values()]
    return sorted(items, key=lambda item: item["latest"], reverse=True)


async def current() -> Row:
    """Текущий вопрос и сколько вопросов за ним. Журнал не читается: `available=false`, это не «вопросов нет»."""
    try:
        items = await _items(await scope.confirmed_refs())
    except SQLAlchemyError:
        log.exception("очередь вопросов Финансиста не прочитана")
        return {"available": False, "question": None, "left": 0}
    return {"available": True, "question": items[0] if items else None, "left": max(len(items) - 1, 0)}


class NotOwn(LookupError):
    """Названа операция вне личных счетов: решение коснулось бы того, чего владелец не видел."""


async def _own(tx_ids: set[int]) -> None:
    if tx_ids - (await feed.named(await scope.confirmed_refs(), tx_ids)).keys():
        raise NotOwn(sorted(tx_ids))


async def decline(suggestion_id: int, seen: str) -> bool:
    """«Нет, это другое»: догадка Финансиста отклонена. Содержание сверяется с прочитанным под блокировкой строки."""
    async def check(row: Row) -> None:
        await _own(journal.named_in(row))

    return await suggestions.reject(suggestion_id, seen=seen, check=check)


async def skip(tx_ids: list[int]) -> None:
    """Владелец не будет отвечать об этих операциях: Финансист к ним не возвращается."""
    await _own(set(tx_ids))
    await suggestions.refuse(tx_ids)
