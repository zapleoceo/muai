"""Открытые вопросы и предложения Финансиста вместе с операциями, о которых они; решения владельца: отказ и подтверждение."""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.finance import feed
from vera_shared.timeutil import utc_naive_now

from dashboard.console.finance import scope
from dashboard.console.financier import hidden_offers, suggestions
from dashboard.console.financier.journal import named_in
from dashboard.console.financier.question_text import Operation, question
from dashboard.console.financier.text_groups import PREFIX
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
LIMIT = 200
ANSWERED = ("question", "explanation")  # на них отвечают объяснением операции, на остальные только отказом
PARTLY_HIDDEN = "Предложение касается и операций вне личных счетов, поэтому его текст здесь не показан."
Row = dict[str, Any]


def _asked(tx: Row) -> Operation:
    return Operation(tx["counterparty"], tx["description"], Decimal(tx["amount"]), tx["currency"],
                     datetime.fromisoformat(tx["at"]).astimezone(st.TZ).date())


def _text(row: Row, operations: list[Row]) -> str:
    """Вопрос собран из операций, которые ещё ждут ответа. Вопросы по тексту банка уже собрал `text_groups`."""
    payload = row["payload"]
    if row["kind"] == "question" and not row["key"].startswith(PREFIX) and (waiting := [tx for tx in operations if tx["open"]]):
        return question(map(_asked, waiting))
    return str(payload.get("question") or payload.get("explanation") or payload.get("excerpt") or "")


def _view(row: Row, known: dict[int, Row]) -> Row:
    named = named_in(row)
    operations = [{key: tx[key] for key in ("id", "at", "account", "amount", "currency", "sign", "counterparty",
                                            "description", "explanation", "future")}
                  | {"open": row["kind"] in ANSWERED and tx["status"] in feed.ANSWERABLE}
                  for ident, tx in known.items() if ident in named]
    hidden = len(named) - len(operations)
    # Текст писался обо всей группе: при скрытых операциях он выдал бы их суммы и получателей
    return {"id": row["id"], "kind": row["kind"], "text": PARTLY_HIDDEN if hidden else _text(row, operations),
            "note": None if hidden else row["payload"].get("note"), "operations": operations, "hidden": hidden,
            "seen": None if hidden else suggestions.content_mark(row)}


def _settled(item: Row) -> bool:
    """Владелец уже ответил обо всём, что названо: строку закроет ближайший проход Финансиста."""
    return (item["kind"] in ANSWERED and bool(item["operations"]) and not item["hidden"]
            and not any(tx["open"] for tx in item["operations"]))


async def open_questions() -> Row:
    """Журнал предложений не читается: `available=false`, остальной экран Финансов работает."""
    try:
        rows = await suggestions.open_list(LIMIT + 1)
    except SQLAlchemyError:
        log.exception("журнал предложений Финансиста не прочитан")
        return {"items": [], "has_more": False, "available": False}
    shown = rows[:LIMIT]
    refs = await scope.confirmed_refs()
    known = await feed.named(refs, {ident for row in shown for ident in named_in(row)})
    marks = await hidden_offers.applied_marks(shown, refs)
    # Исполненное предложение по правилу остаётся на экране, пока владелец не подтвердит его (`applied`)
    items = []
    for row in shown:
        item = _view(row, known)
        mark = None if item["hidden"] else marks.get(row["id"])
        if mark or not _settled(item):
            items.append({**item, "applied": mark})
    return {"items": items, "has_more": len(rows) > LIMIT, "available": True}


async def _hidden(rows: list[Row], refs: set[str]) -> dict[int, int]:
    """Сколько операций вне личных счетов названо в каждой строке."""
    known = await feed.named(refs, {ident for row in rows for ident in named_in(row)})
    return {row["id"]: len(named_in(row) - known.keys()) for row in rows}


async def scoped_suggestions() -> list[Row]:
    """Сырые строки журнала. От строки, где названа операция вне личных счетов, остаются вид, время и их число."""
    rows = await suggestions.open_list()
    refs = await scope.confirmed_refs()
    hidden = await _hidden(rows, refs)
    marks = await hidden_offers.applied_marks([row for row in rows if not hidden[row["id"]]], refs)
    return [{**{key: row[key] for key in ("id", "kind", "status", "created_at")},
             "payload": {"hidden": hidden[row["id"]], "text": PARTLY_HIDDEN}} if hidden[row["id"]]
            else {**row, "seen": suggestions.content_mark(row), "applied": marks.get(row["id"])} for row in rows]


class NamesHidden(LookupError):
    """Отказ закрыл бы и то, чего владелец не видел."""


async def _may_refuse(row: Row) -> None:
    refs = await scope.confirmed_refs()
    if (await _hidden([row], refs))[row["id"]]:
        raise NamesHidden(row["id"])
    if await hidden_offers.applied_marks([row], refs):
        raise suggestions.Changed(row["id"])


async def refuse(suggestion_id: int, seen: str) -> bool:
    """Отказ владельца только от прочитанного: личные счета и содержание сверяются под блокировкой строки."""
    return await suggestions.reject(suggestion_id, seen=seen, check=_may_refuse)


async def confirm_applied(suggestion_id: int, seen: str, operation: str) -> bool:
    """Подтверждение владельца: предложение по правилу уже исполнено этой операцией. Личный контур — только подтверждённые счета."""
    return await hidden_offers.confirm_applied(suggestion_id, await scope.confirmed_refs(), seen=seen,
                                               operation=operation, now=utc_naive_now())
