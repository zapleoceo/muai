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


async def names_hidden(suggestion_id: int) -> bool:
    """Названа ли операция вне личных счетов: отказ закрыл бы и то, чего владелец не видел."""
    row = await suggestions.open_one(suggestion_id)
    named = named_in(row) if row else set()
    return bool(named) and bool(named - set(await feed.named(await scope.confirmed_refs(), named)))
