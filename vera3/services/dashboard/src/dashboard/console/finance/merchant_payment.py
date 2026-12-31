"""Match explicitly numbered card payments across a bank notice and a paid receipt."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from hashlib import sha256

from dashboard.console.finance import receipt

REFERENCE = re.compile(r"\bmerchant[ \t]+reference(?:[ \t]+(?:number|id))?[ \t]*[:#]?[ \t]*"
                       r"([a-z0-9][a-z0-9_-]{5,63})(?![\w-])", re.IGNORECASE)
# Localized control numbers are only accepted for the issuer's paid receipt format.
META_ISSUER = "business-updates.facebook.com"
_META_NOT_INVOICE = re.compile(r"\bэто\s+не\s+сч[её]т\s+на\s+оплату\b", re.IGNORECASE)
_META_PAYMENT_DETAILS = re.compile(r"\bсведения\s+об\s+оплате\b", re.IGNORECASE)
# HTML-to-text extraction can join these adjacent issuer headings without whitespace.
_META_HEADER_JOIN = re.compile(r"(?<=оплату)(?=сведения\s+об\s+оплате)|"
                               r"(?<=оплате)(?=сумма\s+по\s+сч[её]ту\s*:)", re.IGNORECASE)
_META_REFERENCE = re.compile(r"(?<!\w)контрольный[ \t]+номер[ \t]*:[ \t]*"
                             r"([a-z0-9][a-z0-9_-]{5,63})(?![\w-])", re.IGNORECASE)
# FACEBK's descriptor is not the bank's approval code or its own operation reference.
_BIDV_FACEBK = re.compile(r"\bat[ \t]*:[ \t]*facebk[ \t]*\*[ \t]*"
                          r"([a-z0-9][a-z0-9_-]{5,63})(?![\w-])", re.IGNORECASE)
# PostgreSQL's C locale may not fold Cyrillic. Keep the prefilter explicit and portable.
EVIDENCE_LABEL = (r"(?i)(?:merchant[ \t]+reference|"
                  r"[Кк][Оо][Нн][Тт][Рр][Оо][Лл][Ьь][Нн][Ыы][Йй]" "[ \t\u00a0\u202f]+"
                  r"[Нн][Оо][Мм][Ее][Рр]|facebk" "[ \t\u00a0\u202f]*" r"\*)")
_SPACES_MASK = str.maketrans({"\u00a0": " ", "\u202f": " ", "\u2007": " ", "·": "•"})

CARD = re.compile(r"(?:\bcard[ \t]+number[ \t]*:[ \t]*"
                  r"|\b(?:visa|mastercard|card)[ \t]*(?:ending[ \t]+in[ \t]*|[·•]+[ \t]*)"
                  r"|\b(?:visa|mastercard|card)[ \t]*)"
                  r"(?:(?:[*xX•][ \t]*)+)?([0-9]{4})(?!\w)", re.IGNORECASE)
CARD_TAIL = re.compile(r"[0-9]{4}")
BANK, RECEIPT = "bank", "receipt"
Row = dict
Key = tuple[str, str, Decimal, str, str]


def meta_paid_form(body: str, issuer: str) -> bool:
    """A direct Meta issuer's localized paid form, not a generic Russian reference."""
    if issuer.rpartition("@")[2] != META_ISSUER:
        return False
    head = re.split(receipt.QUOTED, body, maxsplit=1)[0].translate(_SPACES_MASK)
    head = _META_HEADER_JOIN.sub(" ", head)
    return bool(_META_NOT_INVOICE.search(head) and _META_PAYMENT_DETAILS.search(head)
                and _META_REFERENCE.search(head))


def extract(text: str, side: str, card: str = "", *,
            meta_paid: bool = False, bidv_card: bool = False) -> dict[str, str]:
    text = text.translate(_SPACES_MASK)
    patterns = [REFERENCE]
    if meta_paid and side == RECEIPT:
        patterns.append(_META_REFERENCE)
    if bidv_card and side == BANK:
        patterns.append(_BIDV_FACEBK)
    refs = {match.casefold() for pattern in patterns for match in pattern.findall(text)
            if any(c.isdigit() for c in match)}
    cards = set(CARD.findall(text)) | ({card} if card else set())
    if len(refs) != 1 or len(cards) != 1:
        return {}
    return {"merchant_ref": sha256(next(iter(refs)).encode()).hexdigest(),
            "merchant_side": side, "card": next(iter(cards))}


def from_letter(body: str, bank_card: str | None, confirmed: bool, *,
                meta_paid: bool = False, bidv_card: bool = False) -> dict[str, str]:
    if not confirmed or bank_card == "":
        return {}
    if bank_card is not None:
        return extract(body, BANK, bank_card, bidv_card=bidv_card)
    return extract(re.split(receipt.QUOTED, body, maxsplit=1)[0], RECEIPT, meta_paid=meta_paid)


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
