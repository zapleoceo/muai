"""Match explicitly numbered card payments across a bank notice and a paid receipt."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from hashlib import sha256

from dashboard.console.finance import receipt

REFERENCE = re.compile(r"\bmerchant[ \t]+reference(?:[ \t]+(?:number|id))?[ \t]*[:#]?[ \t]*"
                       r"([a-z0-9][a-z0-9_-]{5,63})(?![\w-])", re.I)
CARD = re.compile(r"(?:\bcard[ \t]+number[ \t]*:[ \t]*"
                  r"|\b(?:visa|mastercard|card)[ \t]*(?:ending[ \t]+in[ \t]*|[·•]+[ \t]*)"
                  r"|\b(?:visa|mastercard|card)[ \t]*)"
                  r"(?:(?:[*xX•][ \t]*)+)?([0-9]{4})(?!\w)", re.I)
CARD_TAIL = re.compile(r"[0-9]{4}")
BANK, RECEIPT = "bank", "receipt"
Row = dict
Key = tuple[str, str, Decimal, str, str]


def extract(text: str, side: str, card: str = "") -> dict[str, str]:
    refs = {match.casefold() for match in REFERENCE.findall(text) if any(c.isdigit() for c in match)}
    cards = set(CARD.findall(text)) | ({card} if card else set())
    if len(refs) != 1 or len(cards) != 1:
        return {}
    return {"merchant_ref": sha256(next(iter(refs)).encode()).hexdigest(),
            "merchant_side": side, "card": next(iter(cards))}


def from_letter(body: str, bank_card: str | None, confirmed: bool) -> dict[str, str]:
    if not confirmed or bank_card == "":
        return {}
    if bank_card is not None:
        return extract(body, BANK, bank_card)
    return extract(re.split(receipt.QUOTED, body, maxsplit=1)[0], RECEIPT)


def fields(row: Row) -> dict[str, str]:
    return {k: row[k] for k in ("merchant_ref", "merchant_side") if row.get(k)}


def conflicts(one: Row, two: Row) -> bool:
    return bool(one.get("merchant_ref") and two.get("merchant_ref")
                and (one["merchant_ref"] != two["merchant_ref"] or _key(one) != _key(two)))


def _key(row: Row) -> Key | None:
    if (row.get("merchant_ref") and CARD_TAIL.fullmatch(row.get("card") or "")
            and row.get("kind") in ("expense", "refund") and not row.get("conflict")):
        return (row["merchant_ref"], row["card"], Decimal(row["amount"]), row["currency"], row["kind"])
    return None


def pairs(rows: Iterable[Row]) -> list[tuple[Row, Row]]:
    groups: dict[Key, dict[str, list[Row]]] = defaultdict(lambda: {BANK: [], RECEIPT: []})
    for row in rows:
        side = row.get("merchant_side")
        if side in (BANK, RECEIPT) and (key := _key(row)):
            groups[key][side].append(row)
    return [(sides[BANK][0], sides[RECEIPT][0]) for sides in groups.values()
            if len(sides[BANK]) == len(sides[RECEIPT]) == 1]
