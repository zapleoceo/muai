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
    return {"id": row["id"], "kind": row["kind"], "text": _text(row), "note": row["payload"].get("note"),
            "operations": operations, "hidden": len(named) - len(operations)}


def _settled(item: Row) -> bool:
    """Владелец уже ответил обо всём, что названо: строку закроет ближайший проход Финансиста."""
    return (item["kind"] in ANSWERED and bool(item["operations"]) and not item["hidden"]
            and not any(tx["open"] for tx in item["operations"]))


async def open_questions() -> list[Row] | Unavailable:
    rows = await suggestions.open_list(LIMIT)
    if isinstance(rows, Unavailable):
        return rows
    known = await feed.named(await scope.confirmed_refs(), {ident for row in rows for ident in named_in(row)})
    return [item for row in rows if not _settled(item := _view(row, known))]
