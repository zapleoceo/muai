"""Validate the agent's literal claims; no merchant vocabulary and no model-side trust."""
from __future__ import annotations

import hashlib
import re
from typing import Any

from dashboard.console.finance import (
    bidv,
    merchant_payment,
    own_accounts,
    same_purchase,
)
from dashboard.console.financier import pair_sources as src

Row = dict[str, Any]
BY = "agent:financier"
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,63}")
_MASKED = r"(?:[*xX·•][ \t]*){2,}"


def _literal(quote: object, text: str, token: str) -> bool:
    return (isinstance(quote, str) and len(token) + 2 <= len(quote) <= 240 and quote in text
            and token.casefold() in quote.casefold() and "[скрыто]" not in quote)


def _token(text: str, token: str) -> bool:
    return bool(re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", text, re.IGNORECASE))


def _shared_references(descriptor: str, receipt: str) -> set[str]:
    return {
        match[0].casefold()
        for match in re.finditer(r"(?<![\w-])[A-Za-z0-9][A-Za-z0-9_-]{5,63}(?![\w-])", descriptor)
        if any(c.isalpha() for c in match[0]) and any(c.isdigit() for c in match[0])
        and _token(receipt, match[0])
    }


def _eligible_saved(row: Row) -> bool:
    return (same_purchase.live(row) and row["kind"] == "expense" and row.get("payer") == row.get("account_owner") == "self"
            and row.get("repeat") != "monthly" and not row.get("conflict") and src.event_id(row["id"]) is not None)


def validate(saved: Row, documents: dict[int, Row], answer: Row, book: list[Row], docs: list[Row]) -> Row | None:
    """One exact bank evidence (not another spend). All supplied claims are untrusted."""
    if not _eligible_saved(saved) or set(answer) != {"decision", "receipt_event", "bank_event", "reference",
                                                    "receipt_quote", "bank_quote", "card_quote"} or answer["decision"] != "same":
        return None
    a, b, token = answer["receipt_event"], answer["bank_event"], answer["reference"]
    if (type(a) is not int or type(b) is not int or a != src.event_id(saved["id"]) or a == b
            or a not in documents or b not in documents or not isinstance(token, str)
            or not _REFERENCE.fullmatch(token) or not any(c.isdigit() for c in token)
            or not any(c.isalpha() for c in token)):
        return None
    own = bidv.owned(book)
    selected = src.bank(documents[b], own)
    if selected is None or src.bank(documents[a], own) is not None:
        return None
    bank, descriptor = selected
    if not src.same_money(saved, bank) or bank["id"] == saved["id"] or bank.get("conflict"):
        return None
    if bank["classification"] == "unverified" and not same_purchase.proven_account(saved, bank):
        return None
    if saved.get("account_key") and saved["account_key"] != bank["account_key"]:
        return None
    title = own_accounts.read(book).titles.get(bank["account_key"], "")
    if (not saved.get("account_key") and saved.get("account") and title
            and saved["account"].strip().casefold() != title.strip().casefold()):
        return None
    if saved.get("card") not in (None, "", bank["card"]):
        return None
    text = src.receipt_view(documents[a])
    card_quote = answer["card_quote"]
    if (not src.has_amount(text, saved) or not _token(descriptor, token) or not _token(text, token)
            or not _literal(answer["receipt_quote"], text, token) or not _literal(answer["bank_quote"], descriptor, token)
            or not _literal(card_quote, text, bank["card"])
            or not re.search(_MASKED + re.escape(bank["card"]) + r"(?!\d)", card_quote)):
        return None
    # More than one shared reference-shaped token does not establish which is the payment number.
    if (_shared_references(descriptor, text) != {token.casefold()}
            or token.casefold() == (bank.get("bank_code") or "").casefold()):
        return None
    for ident, row in documents.items():
        if ident in (a, b):
            continue
        if _token(src.receipt_view(row), token):
            return None
        # A receipt can contain two different payment numbers, each matching a bank notice.
        other = src.bank(row, own)
        if (
            other
            and src.same_money(saved, other[0])
            and other[0]["card"] == bank["card"]
            and _shared_references(other[1], text) - {(other[0].get("bank_code") or "").casefold()}
        ):
            return None
    peer = bank["id"]
    key = same_purchase.key(saved["id"], peer)
    existing = {r["id"]: r for r in book}
    if peer in existing and not _eligible_saved(existing[peer]):
        return None
    if any(d.get("same") is False and d["id"] == key or
           d.get("same") is True and (saved["id"] in d.get("pair", ()) or peer in d.get("pair", ()))
           for d in docs):
        return None
    ref = hashlib.sha256(token.casefold().encode()).hexdigest()
    if any(r.get("merchant_ref") not in (None, "", ref) for r in (saved, bank, existing.get(peer, {}))):
        return None
    fields = {saved["id"]: {"merchant_ref": ref, "merchant_side": merchant_payment.RECEIPT, "card": bank["card"]},
              peer: {"merchant_ref": ref, "merchant_side": merchant_payment.BANK, "card": bank["card"]}}
    # Exercise the established exact-matching/ownership gates, including conflicts and unique receipt/bank.
    incoming = {**bank, **fields[peer]}
    if peer not in existing and same_purchase.attached_evidence(book, [incoming], same_purchase.Known(docs=docs, evidence=fields)) != {peer: saved["id"]}:
        return None
    if peer in existing:
        if not src.same_money(saved, existing[peer]) or existing[peer].get("account_key") != bank["account_key"]:
            return None
        rows = [{**r, **fields.get(r["id"], {})} for r in book]
        if {saved["id"], peer} not in [{a["id"], b["id"]} for a, b in merchant_payment.pairs(rows)]:
            return None
    return {"pair": sorted((saved["id"], peer)), "same": True, "by": BY,
            "basis": "Финансист: точный номер продавца, карта и исходная сумма подтверждены первоисточниками.",
            "seen": {saved["id"]: same_purchase.facts(saved), peer: same_purchase.facts(existing.get(peer, bank))},
            "agent_evidence": {"fields": fields, "sources": {str(n): src.mark(row) for n, row in documents.items()}}}
