"""Bounded, private sources for one unresolved card purchase. No model or writes."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_money import EventMoneyRow as M
from vera_shared.inbox import event_repo as repo
from vera_shared.login_codes import CODES
from vera_shared.money.amounts import MONEY, parse_money
from vera_shared.office.areas import load_rules
from vera_shared.projects.source_identity import is_sepay_sender
from vera_shared.redact import redact_secrets
from vera_shared.redact_view import redact_view

from dashboard.console.finance import bidv, letter_extract, receipt
from dashboard.console.finance import letter_parts as lp
from dashboard.console.finance import letter_query as lq
from dashboard.console.finance import letter_words as lw

LIMIT = 12
SCAN = 200  # official bank notices of other projects read per purchase; more is refused, not cut
MAX_TEXT = 4500
Row = dict[str, Any]
_ID = re.compile(r"evt-(\d+)-\d+")
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE)
_MASK_CARD = re.compile(r"(?<!\w)\d{4,12}[xX*·•]{2,}\s*(\d{4})(?!\d)")
_HORIZONTAL_SPACES = str.maketrans({"\u00a0": " ", "\u202f": " "})


def canonical(text: str) -> str:
    """One exact comparison surface; original source rows and provenance hashes stay raw."""
    return text.translate(_HORIZONTAL_SPACES)


def event_id(key: str) -> int | None:
    return int(m[1]) if (m := _ID.fullmatch(key)) else None


def mark(row: Row) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def _scope():
    """Owner-allowed personal mail, or the bank's own notice whatever project triage gave it.

    The project label names what the spend was for, not whose account paid: `_admitted` proves the account."""
    return (E.source == "gmail", E.triage_status == "done", *lq._candidate_permitted())


def _columns():
    return (E.id, E.source, E.account, E.project, E.occurred_at.label("at"), E.metadata_.label("meta"),
            E.triage_metadata.label("triage"), E.content_text.label("content"))


def _admitted(row: Row, chats: set[str], own: frozenset[str]) -> bool:
    """One source the Financier may read. A notice filed under another project must be an own-card purchase."""
    meta = row["meta"] or {}
    subject, text = str(meta.get("subject") or ""), row["content"] or ""
    combined = subject + "\n" + text
    if (is_sepay_sender(row["source"], meta) or not lp._eligible(row, chats, own, lq._scope())
            or not lp._issuer(row, meta, subject)
            or len(text) > MAX_TEXT or not text or CODES.search(combined)
            or any(rx.search(combined) for rx in (lw.OUTSIDE, lw.SENSITIVE, lw.FOREIGN, lw.OTHER_PAYER))
            or "other" in (meta.get("payer"), meta.get("account_owner"))):
        return False
    if row["project"] == "personal":
        return True
    # Work-labelled mail stays closed here even when the card is the owner's.
    return not load_rules().is_work_project(row["project"]) and bank(row, own) is not None


async def _misfiled(saved: Row, own: frozenset[str], at: datetime) -> set[int] | None:
    """Own bank notices of this purchase that triage filed under another project.

    The money index covers the personal project only, so such a notice has no index row. The bank adapter
    reads the official notices of the same days and keeps the exact amount on a proven own card."""
    if not own:
        return set()
    stmt = (select(*_columns()).where(*_scope(), E.project.is_distinct_from("personal"),
                                      E.occurred_at >= at - timedelta(days=4), E.occurred_at < at + timedelta(days=5))
            .order_by(E.id).limit(SCAN + 1))
    async with get_session() as db:
        rows = [dict(v) for v in (await db.execute(stmt)).mappings()]
    if len(rows) > SCAN:
        return None
    chats = await repo.work_chats()
    return {row["id"] for row in rows
            if _admitted(row, chats, own) and (found := bank(row, own)) and same_money(saved, found[0])}


async def near_ids(saved: Row, own: frozenset[str]) -> set[int] | None:
    """Amount/currency/date are only a candidate index, never proof. Refuse an overfull group."""
    if not lq.enabled():
        return None
    at = datetime.fromisoformat(saved["day"])
    stmt = (select(M.event_id).join(E, E.id == M.event_id).where(*_scope(), E.project == "personal",
            M.amount == Decimal(saved["amount"]), func.upper(M.currency) == saved["currency"],
            M.occurred_at >= at - timedelta(days=4), M.occurred_at < at + timedelta(days=5))
            .distinct().order_by(M.event_id).limit(LIMIT + 1))
    async with get_session() as db:
        ids = set((await db.execute(stmt)).scalars())
    misfiled = await _misfiled(saved, own, at)
    if misfiled is None:
        return None
    ids |= misfiled
    return ids if len(ids) <= LIMIT else None


async def sources(ids: set[int], own: frozenset[str]) -> dict[int, Row]:
    """Exactly these IDs, no broad chat/search or attachment retrieval. Work/hidden mail stays out."""
    if not ids or len(ids) > LIMIT or not lq.enabled():
        return {}
    stmt = select(*_columns()).where(*_scope(), E.id.in_(ids))
    async with get_session() as db:
        found = [dict(v) for v in (await db.execute(stmt)).mappings()]
    chats = await repo.work_chats()
    return {row["id"]: row for row in found if _admitted(row, chats, own)}


def body(row: Row) -> str:
    text = row["content"].partition("\n---\n")[2] or row["content"]
    return re.split(receipt.QUOTED, text, maxsplit=1)[0]


def visible(text: str) -> str:
    text = _MASK_CARD.sub(r"···· \1", text)
    return canonical(_EMAIL.sub("[email]", redact_secrets(redact_view(text))))


def same_money(saved: Row, other: Row) -> bool:
    return (saved["kind"] == other["kind"] == "expense" and saved["currency"] == other["currency"]
            and Decimal(saved["amount"]) == Decimal(other["amount"])
            and abs((datetime.fromisoformat(saved["day"]) - datetime.fromisoformat(other["day"])).days) <= 3)


def bank(row: Row, own: frozenset[str]) -> tuple[Row, str] | None:
    """Reuse the bank adapter only for verified source, monetary facts and card ownership.
    It does not determine what the vendor's reference means."""
    text, meta = body(row), row["meta"] or {}
    subject, sender = str(meta.get("subject") or ""), str(meta.get("from") or "")
    found = bidv.read(text, subject, sender, list(MONEY.finditer(text)))
    if (not found or found.kind != "expense" or found.cash or not found.card or not found.party
            or bidv.fingerprint(row["account"], found.account) not in own or bidv.refused(text, subject, sender)):
        return None
    items = letter_extract.extract(row, set(), own)
    exact = [i for i in items if i["id"] == f"evt-{row['id']}-{found.index}" and i["kind"] == "expense"
             and i["classification"] in ("receipt", "unverified") and i["card"] == found.card
             and i["payer"] == i["account_owner"] == "self"]
    return (exact[0], visible(found.party)) if len(exact) == 1 else None


def _itemized_total(row: Row, saved: Row, items: list[Row]) -> Row | None:
    """An unfolded itemized receipt with repeated totals and an exact component sum."""
    subject = str((row["meta"] or {}).get("subject") or "")
    text = body(row)
    if (not receipt.PAID_SUBJECT.search(subject) or receipt.OTHER_SUBJECT.search(subject)
            or any(pattern.search(text) for pattern in (lw.DECLINE, lw.HOLD, lw.OFFER))
            or not items or not all(item["classification"] == "receipt" and item["kind"] == "expense"
                                    and item["payer"] == item["account_owner"] == "self"
                                    and item["currency"] == saved["currency"]
                                    and not (item["cited"] or item["inner"] or item["lead"]) for item in items)):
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
            if not same_money(saved, item):
                return None
            totals.append(item)
        elif label in {"item", "subtotal", "delivery", "shipping", "tax", "fee", "discount",
                       "товар", "доставка", "скидка", "налог", "комиссия"}:
            components.append(item["id"])
            net += -amount if label in {"discount", "скидка"} else amount
        else:
            return None
    if len(totals) < 2 or not components or net != Decimal(saved["amount"]):
        return None
    return {**totals[0], "components": components, "repeated_totals": [item["id"] for item in totals[1:]]}


def _receipt_total(row: Row, saved: Row, own: frozenset[str]) -> Row | None:
    """One direct paid document. Its folded components cannot stand for a payment."""
    items = letter_extract.extract(row, set(), own)
    totals = [item for item in items if not item["inner"]]
    if len(totals) != 1:
        return _itemized_total(row, saved, items)
    item = totals[0]
    if (item["lead"] and not item["cited"] and item["classification"] == "receipt"
            and item["payer"] == item["account_owner"] == "self" and same_money(saved, item)
            and all(part["group"] == item["group"] for part in items)):
        return item
    return None


def receipt_view(row: Row) -> str:
    return visible(body(row))


def receipt_context(row: Row, saved: Row, candidates: list[Row]) -> str:
    """Return only evidence windows around amount, card and potential shared tokens; no semantic guess."""
    text = receipt_view(row)
    tokens = {m[0] for candidate in candidates for m in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_-]{5,63}", candidate["descriptor"])
              if any(c.isdigit() for c in m[0]) and any(c.isalpha() for c in m[0])}
    spans = [(m.start(), m.end()) for m in MONEY.finditer(text) if parse_money(m) == (saved["currency"], Decimal(saved["amount"]))]
    for token in tokens | {candidate["card_last4"] for candidate in candidates}:
        spans.extend((m.start(), m.end()) for m in re.finditer(re.escape(token), text, re.IGNORECASE))
    merged: list[list[int]] = []
    for left, right in sorted((max(0, a - 100), min(len(text), b + 100)) for a, b in spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return "\n[…]\n".join(text[a:b] for a, b in merged)


def has_amount(text: str, saved: Row) -> bool:
    return any(parse_money(m) == (saved["currency"], Decimal(saved["amount"])) for m in MONEY.finditer(text))
