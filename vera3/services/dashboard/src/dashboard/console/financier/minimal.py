"""Поля, которые видит модель: суммы, даты, метки и тексты банка целиком. Секреты и коды входа закрываются."""
from __future__ import annotations

from typing import Any

from vera_shared.login_codes import CODES
from vera_shared.redact import MASK, redact_secrets
from vera_shared.redact_view import redact_view


def _day(row: dict[str, Any], *keys: str) -> Any:
    value = next((row[k] for k in keys if row.get(k) is not None), None)
    return value.date() if hasattr(value, "date") and callable(value.date) else value


def _words(row: dict[str, Any], key: str) -> dict[str, Any]:
    value = " ".join(str(row.get(key) or "").split())
    return {key: MASK if CODES.search(value) else redact_secrets(redact_view(value)) or None}


def tx_fields(tx: dict[str, Any], receipt: bool | None = None) -> dict[str, Any]:
    return {"id": tx["id"], "amount": tx["amount"], "currency": tx.get("currency"), "date": _day(tx, "day", "at"),
            "account_id": tx.get("account_id"), "counterparty": tx.get("counterparty_raw") or None,
            "receipt": receipt, "op_type": tx.get("op_type"), **_words(tx, "description")}


def event_fields(event: dict[str, Any], linked: bool) -> dict[str, Any]:
    return {"event_id": event["event_id"], "amount": event.get("amount"), "currency": event.get("currency"),
            "date": _day(event, "occurred_at"), "origin": event.get("origin"), "linked": linked,
            **_words(event, "excerpt")}


def plan_fields(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    keys = ("id", "obligation_id", "title", "direction", "due_on", "due_latest", "amount", "amount_is_estimate",
            "currency", "status")
    return {k: item.get(k) for k in keys}


def obligation_fields(ob: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "direction", "kind", "title", "currency", "total_amount", "remaining_amount", "status")
    return {k: ob.get(k) for k in keys} | _words(ob, "terms")
