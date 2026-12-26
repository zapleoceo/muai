"""Строка письма рядом с журналом: решения владельца, правила получателя, повторы по сумме и дню."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from dashboard.console.finance.letter_fold import foreign
from dashboard.console.finance.letter_words import SETTLED


def group_key(item: dict, record: dict) -> str:
    ident = record.get("verified_recipient") or item["merchant"]["id"]
    if not ident or record.get("payer") != "self" or record.get("account_owner") != "self":
        return ""
    return hashlib.sha256(json.dumps([ident, record["kind"], "self", "self"]).encode()).hexdigest()


def bind_recipient(item: dict, code: str) -> str:
    return hashlib.sha256(json.dumps([item["merchant"]["scope"], "verified", code.strip().casefold()]).encode()).hexdigest()


def rule_for(item: dict, record: dict, state: dict) -> dict | None:
    key = group_key(item, record)
    if not key or item["merchant"]["mixed"] or item["classification"] in ("declined", "hold", "unverified", "bill", "offer"):
        return None
    rule = state.get("rules", {}).get(state.get("links", {}).get(key, key))
    category = item["merchant"]["category"]
    return rule if rule and (not category or category == rule["category"]) else None


def merge_evidence(merged: dict, item: dict) -> None:
    merged["evidence"].append(item["id"])
    merged["others"] = [*merged.get("others", []), *foreign(item)]
    for field in ("payer", "account_owner"):
        if item[field] != merged[field]:
            merged[field] = "unknown"
            merged["reason"] = "В источниках разные сведения об участниках. Сверьте владельца счёта и плательщика."
    if merged["merchant"] != item["merchant"]:
        merged["merchant"]["mixed"] = True


def signature(item: dict) -> tuple:
    return item.get("settled") or item["day"], item["currency"], Decimal(item["amount"])


def moved(item: dict) -> bool:
    """Отказ и предложение денег не двигали: оплата на ту же сумму им не повтор."""
    return item["classification"] not in SETTLED


def saved_ids(rows: list[dict]) -> dict[str, bool]:
    return {r["id"]: not r["archived"] for r in rows if not r.get("reopened")}


def known_signatures(rows: list[dict]) -> set[tuple]:
    known = {signature(r) for r in rows if not r["archived"] and not r.get("reopened")}
    known.update((paid, r["currency"], Decimal(r["amount"])) for r in rows if not r["archived"]
                 for paid in r.get("payments", {}).values())
    return known
