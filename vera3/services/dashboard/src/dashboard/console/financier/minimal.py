"""Что видит модель: только минимальные структурированные поля, без текста переписки и описаний.

Ответы инструментов и событие разбора уходят в запрос Брокеру, поэтому сюда не попадают ни выдержки
из чеков, ни описание операции, ни условия обязательства словами — только суммы, даты, метки и признаки.
"""
from __future__ import annotations

from typing import Any

LABEL = 80


def _day(row: dict[str, Any], *keys: str) -> Any:
    value = next((row[k] for k in keys if row.get(k) is not None), None)
    return value.date() if hasattr(value, "date") and callable(value.date) else value


def tx_fields(tx: dict[str, Any], receipt: bool | None = None) -> dict[str, Any]:
    return {"id": tx["id"], "amount": tx["amount"], "currency": tx.get("currency"), "date": _day(tx, "day", "at"),
            "account_id": tx.get("account_id"), "counterparty": (tx.get("counterparty_raw") or "")[:LABEL] or None,
            "receipt": receipt}


def event_fields(event: dict[str, Any], linked: bool) -> dict[str, Any]:
    return {"event_id": event["event_id"], "amount": event.get("amount"), "currency": event.get("currency"),
            "date": _day(event, "occurred_at"), "origin": event.get("origin"), "linked": linked}


def plan_fields(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    keys = ("id", "obligation_id", "title", "direction", "due_on", "due_latest", "amount", "amount_is_estimate",
            "currency", "status")
    return {k: item.get(k) for k in keys}


def obligation_fields(ob: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "direction", "kind", "title", "currency", "total_amount", "remaining_amount", "status")
    return {k: ob.get(k) for k in keys}
