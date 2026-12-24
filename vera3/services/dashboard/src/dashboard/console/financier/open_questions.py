"""Открытые вопросы и предложения Финансиста вместе с операциями, о которых они. Только чтение."""
from __future__ import annotations

from typing import Any

from vera_shared.finance import feed

from dashboard.console.finance import scope
from dashboard.console.financier import suggestions
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.journal import named_in

LIMIT = 200
ANSWERED = ("question", "explanation")  # на них отвечают объяснением операции, на остальные только отказом
OPEN = ("unknown", "needs_owner")  # что принимает `feed.classify`
PARTLY_HIDDEN = "Предложение касается и операций вне личных счетов, поэтому его текст здесь не показан."
Row = dict[str, Any]


def _text(row: Row) -> str:
    payload = row["payload"]
    return str(payload.get("question") or payload.get("explanation") or payload.get("excerpt") or "")


def _view(row: Row, known: dict[int, Row]) -> Row:
    named = named_in(row)
    operations = [{key: tx[key] for key in ("id", "at", "account", "amount", "currency", "sign", "counterparty",
                                            "description", "explanation")}
                  | {"open": row["kind"] in ANSWERED and tx["status"] in OPEN}
                  for ident, tx in known.items() if ident in named]
    hidden = len(named) - len(operations)
    # Текст писался обо всей группе: при скрытых операциях он выдал бы их суммы и получателей
    return {"id": row["id"], "kind": row["kind"], "text": PARTLY_HIDDEN if hidden else _text(row),
            "note": None if hidden else row["payload"].get("note"), "operations": operations, "hidden": hidden}


def _settled(item: Row) -> bool:
    """Владелец уже ответил обо всём, что названо: строку закроет ближайший проход Финансиста."""
    return (item["kind"] in ANSWERED and bool(item["operations"]) and not item["hidden"]
            and not any(tx["open"] for tx in item["operations"]))


async def open_questions() -> Row | Unavailable:
    rows = await suggestions.open_list(LIMIT + 1)
    if isinstance(rows, Unavailable):
        return rows
    shown = rows[:LIMIT]
    known = await feed.named(await scope.confirmed_refs(), {ident for row in shown for ident in named_in(row)})
    return {"items": [item for row in shown if not _settled(item := _view(row, known))],
            "has_more": len(rows) > LIMIT}


async def _hidden(rows: list[Row]) -> dict[int, int]:
    """Сколько операций вне личных счетов названо в каждой строке."""
    known = await feed.named(await scope.confirmed_refs(), {ident for row in rows for ident in named_in(row)})
    return {row["id"]: len(named_in(row) - known.keys()) for row in rows}


async def scoped_suggestions() -> list[Row] | Unavailable:
    """Сырые строки журнала. Содержание строки, где названа операция вне личных счетов, заменено их числом."""
    rows = await suggestions.open_list()
    if isinstance(rows, Unavailable):
        return rows
    hidden = await _hidden(rows)
    return [{**row, "payload": {"hidden": hidden[row["id"]], "text": PARTLY_HIDDEN}} if hidden[row["id"]] else row
            for row in rows]


class NamesHidden(LookupError):
    """Отказ закрыл бы и то, чего владелец не видел."""


async def refuse(suggestion_id: int) -> bool | Unavailable:
    """Отказ владельца только от того, что проверено: строка, изменившаяся после проверки, остаётся открытой."""
    row = await suggestions.open_one(suggestion_id)
    if row is not None and (await _hidden([row]))[suggestion_id]:
        raise NamesHidden(suggestion_id)
    return await suggestions.reject(suggestion_id, seen=row["payload"] if row else None)
