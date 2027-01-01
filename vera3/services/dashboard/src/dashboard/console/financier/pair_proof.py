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
from dashboard.console.financier import pair_receipt
from dashboard.console.financier import pair_sources as src

Row = dict[str, Any]
BY = "agent:financier"
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,63}")
_QUOTES = ("receipt_quote", "bank_quote", "card_quote")


def _literal(quote: object, text: str, token: str) -> bool:
    if not isinstance(quote, str):
        return False
    quote, text = src.canonical(quote), src.canonical(text)
    return (len(token) + 2 <= len(quote) <= 240 and quote in text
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
    found = inspect(saved, documents, answer, book, docs)
    return None if isinstance(found, str) else found


def _quotes(answer: Row, text: str, descriptor: str, token: str, card: str, *, named: bool = False) -> str | None:
    """The first literal claim that the sources do not carry. The code names the check, never the text.

    `named`: the payment network may stand for the mask, «MasterCard 1234»."""
    card_quote = answer["card_quote"]
    if isinstance(card_quote, str):
        card_quote = src.canonical(card_quote)
    text, descriptor = src.canonical(text), src.canonical(descriptor)
    if not _token(descriptor, token):
        return "reference_absent_in_bank"
    if not _token(text, token):
        return "reference_absent_in_receipt"
    if not _literal(answer["receipt_quote"], text, token):
        return "receipt_quote"
    if not _literal(answer["bank_quote"], descriptor, token):
        return "bank_quote"
    if not _literal(card_quote, text, card):
        return "card_quote"
    if (not re.search(pair_receipt.MASKED + re.escape(card) + r"(?!\d)", card_quote)
            and not (named and card in pair_receipt.cards(card_quote))):
        return "card_mask"
    return None


def inspect(saved: Row, documents: dict[int, Row], answer: Row, book: list[Row], docs: list[Row]) -> Row | str:
    """The proof, or the code of the first refused check. A code holds no source text, number or sum."""
    if not _eligible_saved(saved):
        return "saved_ineligible"
    if set(answer) - {"total_quote"} != {"decision", "receipt_event", "bank_event", "reference", *_QUOTES} or answer["decision"] != "same":
        return "answer_shape"
    a, b, token = answer["receipt_event"], answer["bank_event"], answer["reference"]
    if (type(a) is not int or type(b) is not int or src.event_id(saved["id"]) not in (a, b) or a == b
            or a not in documents or b not in documents):
        return "answer_events"
    if (not isinstance(token, str) or not _REFERENCE.fullmatch(token) or not any(c.isdigit() for c in token)
            or not any(c.isalpha() for c in token)):
        return "reference_shape"
    own = bidv.owned(book)
    selected = src.bank(documents[b], own)
    if selected is None or src.bank(documents[a], own) is not None:
        return "bank_source"
    bank, descriptor = selected
    reverse = b == src.event_id(saved["id"])
    if not src.same_money(saved, bank) or bank.get("conflict"):
        return "bank_money"
    if bank["classification"] == "unverified" and not same_purchase.proven_account(saved, bank):
        return "bank_account"
    if saved.get("account_key") and saved["account_key"] != bank["account_key"]:
        return "bank_account"
    title = own_accounts.read(book).titles.get(bank["account_key"], "")
    if (not saved.get("account_key") and saved.get("account") and title
            and saved["account"].strip().casefold() != title.strip().casefold()):
        return "bank_account"
    if saved.get("card") not in (None, "", bank["card"]):
        return "bank_card"
    text = src.receipt_view(documents[a])
    if not src.has_amount(text, saved):
        return "receipt_amount"
    if reverse:  # the same one-paragraph surface that the agent was given
        text, descriptor = src.flat(text), src.flat(descriptor)
        answer = {k: src.flat(v) if k in (*_QUOTES, "total_quote") and isinstance(v, str) else v for k, v in answer.items()}
    if refused := _quotes(answer, text, descriptor, token, bank["card"], named=reverse):
        return refused
    # More than one shared reference-shaped token does not establish which is the payment number.
    if _shared_references(descriptor, text) != {token.casefold()}:
        return "reference_not_single"
    if token.casefold() == (bank.get("bank_code") or "").casefold():
        return "reference_is_bank_code"
    for ident, row in documents.items():
        if ident in (a, b):
            continue
        if (reverse and src.bank(row, own) is None and _shared_references(descriptor, src.receipt_view(row))
                and pair_receipt.total(row, saved, own)):
            return "second_receipt_candidate"
        if _token(src.receipt_view(row), token):
            return "reference_in_other_source"
        # A receipt can contain two different payment numbers, each matching a bank notice.
        other = src.bank(row, own)
        if (
            other
            and src.same_money(saved, other[0])
            and other[0]["card"] == bank["card"]
            and _shared_references(other[1], text) - {(other[0].get("bank_code") or "").casefold()}
        ):
            return "second_bank_candidate"
    candidate = bank
    if reverse:
        if (bank["id"] != saved["id"] or bank["classification"] != "receipt"
                or saved.get("account_key") != bank["account_key"]
                or any(src.event_id(row["id"]) == a for row in book)):
            return "posted_bank"
        if pair_receipt.cards(text) != {bank["card"]}:
            return "receipt_card_not_single"
        candidate = pair_receipt.examine(documents[a], saved, own)
        if isinstance(candidate, str):
            return candidate
        if candidate.get("unfolded") and not pair_receipt.total_quoted(answer.get("total_quote"), text, saved):
            return "total_quote"
    peer = candidate["id"]
    key = same_purchase.key(saved["id"], peer)
    existing = {r["id"]: r for r in book}
    if peer in existing and not _eligible_saved(existing[peer]):
        return "peer_ineligible"
    if any(d.get("same") is False and d["id"] == key or
           d.get("same") is True and (saved["id"] in d.get("pair", ()) or peer in d.get("pair", ()))
           for d in docs):
        return "pair_decided"
    ref = hashlib.sha256(token.casefold().encode()).hexdigest()
    if any(r.get("merchant_ref") not in (None, "", ref) for r in (saved, bank, candidate, existing.get(peer, {}))):
        return "other_reference_known"
    receipt_key = peer if reverse else saved["id"]
    fields = {receipt_key: {"merchant_ref": ref, "merchant_side": merchant_payment.RECEIPT, "card": bank["card"]},
              bank["id"]: {"merchant_ref": ref, "merchant_side": merchant_payment.BANK, "card": bank["card"]}}
    # Exercise the established exact-matching/ownership gates, including conflicts and unique receipt/bank.
    incoming = {**candidate, **fields[peer]}
    if peer not in existing and same_purchase.attached_evidence(book, [incoming], same_purchase.Known(docs=docs, evidence=fields)) != {peer: saved["id"]}:
        return "evidence_gate"
    if peer in existing:
        if not src.same_money(saved, existing[peer]) or existing[peer].get("account_key") != bank["account_key"]:
            return "peer_changed"
        rows = [{**r, **fields.get(r["id"], {})} for r in book]
        if {saved["id"], peer} not in [{a["id"], b["id"]} for a, b in merchant_payment.pairs(rows)]:
            return "pair_gate"
    return {"pair": sorted((saved["id"], peer)), "same": True, "by": BY,
            "basis": "Финансист: точный номер продавца, карта и исходная сумма подтверждены первоисточниками.",
            "seen": {saved["id"]: same_purchase.facts(saved), peer: same_purchase.facts(existing.get(peer, candidate))},
            "agent_evidence": {**({"relation": "total", "components": candidate.get("components", []),
                                 "repeated_totals": candidate.get("repeated_totals", [])} if reverse else {}), "fields": fields, "sources": {str(n): src.mark(row) for n, row in documents.items()}}}
