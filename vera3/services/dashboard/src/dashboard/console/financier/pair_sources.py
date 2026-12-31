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
from vera_shared.projects.source_identity import is_sepay_sender
from vera_shared.redact import redact_secrets
from vera_shared.redact_view import redact_view

from dashboard.console.finance import bidv, letter_extract, receipt
from dashboard.console.finance import letter_parts as lp
from dashboard.console.finance import letter_query as lq
from dashboard.console.finance import letter_words as lw

LIMIT = 12
MAX_TEXT = 4500
Row = dict[str, Any]
_ID = re.compile(r"evt-(\d+)-\d+")
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE)
_MASK_CARD = re.compile(r"(?<!\w)\d{4,12}[xX*·•]{2,}\s*(\d{4})(?!\d)")


def event_id(key: str) -> int | None:
    return int(m[1]) if (m := _ID.fullmatch(key)) else None


def mark(row: Row) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def _scope():
    return (E.project == "personal", E.source == "gmail", E.triage_status == "done", *lq._source_scope())


async def near_ids(saved: Row) -> set[int] | None:
    """Amount/currency/date are only a candidate index, never proof. Refuse an overfull group."""
    if not lq.enabled():
        return None
    at = datetime.fromisoformat(saved["day"])
    stmt = (select(M.event_id).join(E, E.id == M.event_id).where(*_scope(),
            M.amount == Decimal(saved["amount"]), func.upper(M.currency) == saved["currency"],
            M.occurred_at >= at - timedelta(days=4), M.occurred_at < at + timedelta(days=5))
            .distinct().order_by(M.event_id).limit(LIMIT + 1))
    async with get_session() as db:
        ids = set((await db.execute(stmt)).scalars())
    return ids if len(ids) <= LIMIT else None


async def sources(ids: set[int], own: frozenset[str]) -> dict[int, Row]:
    """Exactly these IDs, no broad chat/search or attachment retrieval. Work/hidden mail stays out."""
    if not ids or len(ids) > LIMIT or not lq.enabled():
        return {}
    stmt = select(E.id, E.source, E.account, E.project, E.occurred_at.label("at"),
                  E.metadata_.label("meta"), E.triage_metadata.label("triage"),
                  E.content_text.label("content")).where(*_scope(), E.id.in_(ids))
    async with get_session() as db:
        found = [dict(v) for v in (await db.execute(stmt)).mappings()]
    chats = await repo.work_chats()
    result = {}
    for row in found:
        meta = row["meta"] or {}
        subject, body = str(meta.get("subject") or ""), row["content"] or ""
        combined = subject + "\n" + body
        if (is_sepay_sender(row["source"], meta) or not lp._eligible(row, chats, own, lq._scope())
                or not lp._issuer(row, meta, subject)
                or len(body) > MAX_TEXT or not body or CODES.search(combined)
                or any(rx.search(combined) for rx in (lw.OUTSIDE, lw.SENSITIVE, lw.FOREIGN, lw.OTHER_PAYER))
                or "other" in (meta.get("payer"), meta.get("account_owner"))):
            continue
        result[row["id"]] = row
    return result


def body(row: Row) -> str:
    text = row["content"].partition("\n---\n")[2] or row["content"]
    return re.split(receipt.QUOTED, text, maxsplit=1)[0]


def visible(text: str) -> str:
    text = _MASK_CARD.sub(r"···· \1", text)
    return _EMAIL.sub("[email]", redact_secrets(redact_view(text)))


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
