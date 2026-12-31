"""Имена и разбор операций из `fin_transactions` для общей истории: одна операция — одна строка."""
from __future__ import annotations

from collections.abc import Callable

from vera_shared.finance import feed

from dashboard.console.finance import own_transfers, scope


def _row(tx: dict, account_id: Callable[[str, str], str]) -> dict:
    """Операция счёта, которой нет ни в журнале, ни в выписке экрана: например, отклонённое владельцем предложение."""
    source, _, key = tx["ref"].partition(":")
    return {"id": f"feed:{tx['id']}", "origin": "feed", "day": tx["day"], "movement_day": tx["day"],
            "title": tx["counterparty"] or tx["description"] or "Операция без описания",
            "kind": "expense" if tx["sign"] == "out" else "income", "amount": tx["amount"].lstrip("-"),
            "currency": tx["currency"] or "", "account": tx["account"]["name"], "account_id": account_id(source, key),
            "account_source": tx["account"]["label"], "account_owner": "self", "txs": [tx]}


async def attach(operations: list[dict], account_id: Callable[[str, str], str], *, review_only: bool = False) -> None:
    """Дописывает строкам `txs`; операции ленты без своей строки добавляет в конец списка."""
    if not feed.shown():
        return
    refs = await scope.confirmed_refs()
    transactions = await feed.everything(refs, review_only=True) if review_only else await feed.everything(refs)
    found = {tx["key"]: tx for tx in transactions}
    for row in operations:
        if txs := [found.pop(key) for key in row.get("keys", []) if key in found]:
            row["txs"] = txs
            if row["origin"] == "statement" and row["status"] != own_transfers.STATUS:
                row["title"] = txs[0]["counterparty"] or txs[0]["description"] or row["title"]
    operations.extend(_row(tx, account_id) for tx in found.values())
