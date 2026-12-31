"""Общий разбор одного письма: части текста, продавец, направление суммы, цитаты, отправитель и вид чата."""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from email.utils import parseaddr

from vera_shared.inbox import read_policy as policy
from vera_shared.media_policy import classify_chat_kind
from vera_shared.money.amounts import MASK, parse_money
from vera_shared.projects.source_identity import is_veranda_mail
from vera_shared.redact_view import redact_view

from dashboard.console.finance import bidv, receipt
from dashboard.console.finance.letter_words import (
    CONDITION,
    CONFIRM,
    CREDIT,
    DEBIT,
    DECLINE,
    GENERIC,
    HOLD,
    ISSUED,
    OUT,
    PATTERNS,
    RELAYED,
    REPLY,
    SIGNED,
)


def _merchant(row: dict) -> dict:
    meta = row["meta"] or {}
    gateway = meta.get("is_aggregator") or meta.get("payment_gateway") or meta.get("is_gateway")
    gateway = gateway or str(meta.get("merchant_type", "")).casefold() in ("processor", "gateway", "aggregator")
    gateway = gateway or str(meta.get("merchant_name", "")).strip().casefold() in {
        "paypal", "stripe", "square", "payoneer", "momo", "google pay", "apple pay",
    }
    field = "submerchant_id" if gateway else "merchant_id"
    if not gateway and not meta.get(field):
        field = "counterparty_id"
        if not meta.get(field) and meta.get("counterparty_verified") is True:
            field = "counterparty_mask"
    ident = meta.get(field)
    name = meta.get("submerchant_name") if gateway else meta.get("merchant_name") or meta.get("counterparty_name")
    if not isinstance(ident, (str, int)) or str(ident).strip().casefold() in ("unknown", "n/a", "none", "null", "0"):
        ident = None
    processor = str(meta.get("merchant_id") or meta.get("payment_gateway") or "") if gateway else ""
    scope = [row["source"], row["account"], field, processor, str(ident).strip()]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest() if ident and str(ident).strip() else ""
    return {"id": key, "scope": hashlib.sha256(json.dumps(scope[:2]).encode()).hexdigest(),
            "name": _shown(name)[:80],
            "category": redact_view(str(meta.get("receipt_category") or ""))[:80],
            "mixed": bool(meta.get("mixed_merchant") or meta.get("mixed_receipt"))}


def _name(source: str) -> str:
    return policy.NAMES[policy.channel(source)]


def _party(value: object) -> str:
    return value if value in ("self", "other") else "unknown"


def _eligible(row, chats, own, scope):
    if is_veranda_mail(row["source"], row["account"], row.get("meta")) or (row["source"], row["account"]) not in scope:
        return False
    cross_project = row["project"] != "personal"
    meta = row.get("meta") or {}
    if cross_project and (row["source"] != "gmail" or not own or "other" in (meta.get("account_owner"), meta.get("payer"))):
        return False
    # Exact account proof is required later. Ignore only the mistaken project label, not actual work clues.
    return (policy.visible(row) and not policy.work_source(row, chats)
            and not policy.names_work({**row, "project": "personal"} if cross_project else row))


def _parts(row: dict):
    body = row["content"] or ""
    yield body.partition("\n---\n")[2] or body, bool((row["meta"] or {}).get("media_kind"))
    # Only text that the existing pipeline already extracted. Never fetch bytes, URLs or external OCR.
    extra = row.get("extra")
    if not isinstance(extra, dict) or not isinstance(extra.get("attachments"), list):
        return
    for item in extra["attachments"]:
        if isinstance(item, dict):
            text = item.get("text") or item.get("ocr_text")
            if isinstance(text, str) and text.strip():
                yield text, True


def _proof(*fields: str) -> str:
    return ISSUED + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _direction(before: str, local: str, subject: str) -> str | None:
    # A sign belongs only to its own money token. Never infer it from a phone,
    # date, reference or an unrelated line of the bank notification.
    sign = SIGNED.search(before)
    label = before.rstrip().split("\n")[-1]
    incoming, outgoing = bool(CREDIT.search(label)), bool(DEBIT.search(label))
    for primary, context in ((True, local), (False, subject)):
        kinds = [k for k, rx in PATTERNS if k != "unknown" and rx.search(context)]
        if kinds and kinds[0] in ("transfer", "refund", "bill", "receivable", "payable"):
            return kinds[0]
        if primary and (sign or incoming or outgoing):
            if sign:
                incoming |= sign[1] == "+" or "income" in kinds
                outgoing |= sign[1] != "+" or bool(OUT.search(local))
            if incoming and outgoing:
                return "unknown"
            return "income" if incoming else "expense"
        if "income" in kinds:
            return "unknown" if OUT.search(context) else "income"
        if kinds and (not GENERIC.search(context) or OUT.search(context) or CONFIRM.search(context)
                      or HOLD.search(context) or DECLINE.search(context)):
            return kinds[0]
    return "unknown" if GENERIC.search(local + " " + subject) else None


def _transfer_pair(body: str, subject: str, matches: list[re.Match]) -> bool:
    """One two-sided bank receipt, not two independent ledger entries."""
    if len(matches) != 2 or not re.search(r"transfer|chuyển (?:tiền|khoản)|перевод", subject, re.I):
        return False
    first, second = matches
    if parse_money(first) != parse_money(second):
        return False
    left = body[:first.start()][-100:]
    right = body[first.end():second.start()][-100:]
    # SmartBanking receipts describe the debit account separately from the
    # transaction amount; the beneficiary's credit is not a second movement.
    bank_receipt = (re.fullmatch(r"(?:fwd:\s*)*interbank transfer receipt", subject.strip(), re.I)
                    and re.search(r"(?im)^\s*debit account\b", body[:first.start()])
                    and re.search(r"\btransaction amount\b[^\n]*$", left.rstrip(), re.I)
                    and CREDIT.search(right))
    return bool(bank_receipt or (DEBIT.search(left) and CREDIT.search(right))
                or (CREDIT.search(left) and DEBIT.search(right)))


def _shown(text: object) -> str:
    return MASK.sub("•••", redact_view(str(text or "")))


def _bank_notes(bank: bidv.Letter, dated: bool, currency: str, fee: tuple[str, Decimal] | None) -> list[str]:
    notes = []
    if not dated:
        notes.append("Дата операции в письме не читается, показана дата письма. Сверьте по выписке")
    if fee:
        notes.append(f"Комиссия банка отдельно: {fee[1]} {fee[0]}")
    if bank.kind != "unknown" and currency != "VND":
        notes.append("Это сумма покупки. Сколько списано со счёта в донгах, письмо не сообщает")
    return notes


def _quoted(body: str, matches: list[re.Match]) -> tuple[set[int], set[int]]:
    """Lines marked as a quote, and amounts after a reply header: there the author's own words may follow the old letter."""
    marked = {i for i, m in enumerate(matches)
              if body[body.rfind("\n", 0, m.start())+1:m.start()].lstrip().startswith(">")}
    boundary = REPLY.search(body)
    return marked, {i for i, m in enumerate(matches) if boundary and m.start() >= boundary.start()} - marked


def _issuer(row: dict, meta: dict, subject: str) -> str:
    """The mailbox that numbered the payment. A forwarded or answered letter proves nothing about the first one."""
    if row["source"] != "gmail" or RELAYED.match(subject) or REPLY.search(row["content"] or ""):
        return ""
    return parseaddr(str(meta.get("from") or ""))[1].casefold()


def _document(body: str, subject: str, matches: list[re.Match], marked: set[int], after: set[int], *, meta_form: bool = False) -> receipt.Receipt | None:
    """Forwarded receipts use the old letter; a verified Meta paid form uses the existing paid-TOTAL interpretation."""
    whole = len(marked | after) == len(matches)
    return receipt.read(body, "Payment receipt: " + subject if meta_form else subject, matches, marked if whole else marked | after)


def _document_status(found: receipt.Receipt, near: str, body: str) -> str:
    if not found.paid:
        return "bill"
    if DECLINE.search(near) and not CONDITION.search(near):
        return "declined"
    if HOLD.search(near):
        return "hold"
    return "unverified" if DECLINE.search(body) else "receipt"


def _public_chat(row: dict, meta: dict) -> bool:
    """A broadcast channel, or a group the owner reads and never writes to. A family group is a supergroup too: it stays."""
    if row["source"] != "telegram" or meta.get("direction") != "received":
        return False
    kind = meta.get("chat_kind") or classify_chat_kind(str(meta.get("chat_type")), bool(meta.get("is_supergroup")))
    return kind == "channel" or kind == "group" and meta.get("owner_participates") is False


def _receipt_numbers(text: str, ref: re.Match | None, slip: receipt.Receipt | None, cited: bool, number: str) -> tuple[dict[str, set[str]], str]:
    numbers = {k: receipt.numbers(k, text) for k in receipt.NUMBERS}
    if ref:
        numbers["payment"] = {re.sub(r"[^a-z0-9]", "", ref[1].casefold())}
    normalized = re.sub(r"[^a-z0-9]", "", (ref[1] if ref else slip.known if slip and not cited else number).casefold())
    return numbers, normalized
