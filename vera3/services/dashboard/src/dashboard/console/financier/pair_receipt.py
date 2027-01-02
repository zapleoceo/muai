"""The merchant's receipt of one already posted bank purchase: what may be shown to the agent and what it may prove.

The layout and the language of a receipt are for the agent to read. Code only refuses contradictions; every refusal
is a code without source text."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from vera_shared.money.amounts import MONEY, parse_money

from dashboard.console.finance import letter_extract, merchant_payment, receipt
from dashboard.console.finance import letter_words as lw
from dashboard.console.financier import pair_sources as src

MASKED = r"(?:[*xX·•][ \t]*){2,}"
_TAIL = re.compile(MASKED + r"(\d{4})(?!\d)")
_COMPONENTS = {"item", "subtotal", "delivery", "shipping", "tax", "fee", "discount",
               "товар", "доставка", "скидка", "налог", "комиссия"}
_WINDOW = 100
Row = dict[str, Any]


def cards(text: str) -> set[str]:
    """Card tails that the receipt names, by a mask or by the payment network («MasterCard 1234»)."""
    return set(_TAIL.findall(text)) | set(merchant_payment.CARD.findall(text))


def context(row: Row, saved: Row, candidates: list[Row], *, whole: bool = False) -> str:
    """Only evidence windows around the amount, card and potential shared tokens; no semantic guess.

    `whole` also keeps every other amount with its label: the agent tells the total from the parts itself."""
    text = src.receipt_view(row)
    tokens = {m[0] for candidate in candidates for m in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_-]{5,63}", candidate["descriptor"])
              if any(c.isdigit() for c in m[0]) and any(c.isalpha() for c in m[0])}
    spans = [m.span() for m in MONEY.finditer(text)
             if whole or parse_money(m) == (saved["currency"], Decimal(saved["amount"]))]
    for token in tokens | {candidate["card_last4"] for candidate in candidates}:
        spans.extend(m.span() for m in re.finditer(re.escape(token), text, re.IGNORECASE))
    merged: list[list[int]] = []
    for left, right in sorted((max(0, a - _WINDOW), min(len(text), b + _WINDOW)) for a, b in spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    parts = [text[a:b] for a, b in merged]
    return "\n[…]\n".join(map(src.flat, parts) if whole else parts)


def total_quoted(quote: object, text: str, saved: Row) -> bool:
    """A literal part of the receipt that holds the posted sum with its label and no other sum."""
    if not isinstance(quote, str) or not len(quote) <= 240 or quote not in text:
        return False
    # «MasterCard 1234 USD 2.20»: the card tail next to a currency is not one more sum.
    quote = merchant_payment.CARD.sub(" ", quote)
    sums = [parse_money(m) for m in MONEY.finditer(quote)]
    return (bool(sums) and set(sums) == {(saved["currency"], Decimal(saved["amount"]))}
            and any(c.isalpha() for c in MONEY.sub(" ", quote)))


def _itemized(text: str, saved: Row, items: list[Row]) -> Row | str | None:
    """A receipt with one labelled sum per line. None: another layout, its parts are not known to code."""
    if not all(item["classification"] == "receipt" and item["kind"] == "expense" and item["currency"] == saved["currency"]
               and not (item["cited"] or item["inner"] or item["lead"]) for item in items):
        return None
    totals, components = [], []
    net = Decimal(0)
    lines = [line.strip() for line in text.splitlines() if MONEY.search(line)]
    if len(lines) != len(items) or len(list(MONEY.finditer(text))) != len(items):
        return None
    for line, item in zip(lines, items, strict=True):
        match = MONEY.search(line)
        if line[match.end():].strip() or parse_money(match) != (item["currency"], Decimal(item["amount"])):
            return None
        label = line[:match.start()].strip().rstrip(":").strip().casefold()
        amount = Decimal(item["amount"])
        if receipt.TOTAL.fullmatch(label):
            if not src.same_money(saved, item):
                return "receipt_other_total"
            totals.append(item)
        elif label in _COMPONENTS:
            components.append(item["id"])
            net += -amount if label in {"discount", "скидка"} else amount
        else:
            return None
    if len(totals) < 2 or not components:
        return None
    if net != Decimal(saved["amount"]):
        return "receipt_breakdown"
    return {**totals[0], "components": components, "repeated_totals": [item["id"] for item in totals[1:]]}


def _unfolded(text: str, saved: Row, items: list[Row]) -> Row | str:
    """Any other layout, such as one paragraph. Which sum is the total is the agent's claim: it has to quote it."""
    if any(item["cited"] for item in items):
        return "receipt_quoted"
    if any(item["currency"] != saved["currency"] for item in items):
        return "receipt_currency"
    labelled = {parse_money(m) for m in MONEY.finditer(text)
                if any(rx.search(text[max(0, m.start() - 60):m.start()].rstrip()) for rx in (receipt.TOTAL, receipt.PAID))}
    if labelled and (saved["currency"], Decimal(saved["amount"])) not in labelled:
        return "receipt_other_total"
    exact = [item for item in items if not item["inner"] and item["classification"] == "receipt" and src.same_money(saved, item)]
    if not exact:
        return "receipt_amount_unproven"
    chosen = next((item for item in exact if item["lead"]), exact[0])
    rest = [item for item in items if item is not chosen]
    return {**chosen, "unfolded": True, "components": [item["id"] for item in rest if not src.same_money(saved, item)],
            "repeated_totals": [item["id"] for item in rest if src.same_money(saved, item)]}


def examine(row: Row, saved: Row, own: frozenset[str]) -> Row | str:
    """The one sum of a paid document that stands for the posted purchase, or the code of the first refusal.

    An unnamed payer is not a refusal: the card of the receipt has to match the bank notice (`pair_proof`)."""
    items = letter_extract.extract(row, set(), own)
    if not items:
        return "receipt_no_amounts"
    if any("other" in (item["payer"], item["account_owner"]) for item in items):
        return "receipt_other_payer"
    outer = [item for item in items if not item["inner"]]
    if len(outer) == 1 and outer[0]["lead"] and not outer[0]["cited"]:
        item = outer[0]
        if not src.same_money(saved, item):
            return "receipt_other_total"
        if (item["classification"] == "receipt" and item["payer"] == item["account_owner"] == "self"
                and all(part["group"] == item["group"] for part in items)):
            return item
    text = src.body(row)
    if receipt.OTHER_SUBJECT.search(str((row["meta"] or {}).get("subject") or "")):
        return "receipt_subject"
    for code, pattern in (("receipt_declined", lw.DECLINE), ("receipt_hold", lw.HOLD), ("receipt_offer", lw.OFFER)):
        if pattern.search(text):
            return code
    found = _itemized(text, saved, items)
    return _unfolded(text, saved, items) if found is None else found


def total(row: Row, saved: Row, own: frozenset[str]) -> Row | None:
    """Its folded components cannot stand for a payment."""
    found = examine(row, saved, own)
    return None if isinstance(found, str) else found
