"""Bounded, private sources for one unresolved card purchase. No model or writes."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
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


def flat(text: str) -> str:
    """One paragraph: the line breaks and padding of a flattened HTML letter carry no meaning."""
    return " ".join(text.split())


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


def refusal(row: Row, chats: set[str], own: frozenset[str]) -> str | None:
    """Why the Financier may not read this source, as an impersonal code. None: the source is allowed.

    A notice filed under another project must be an own-card purchase."""
    meta = row["meta"] or {}
    subject, text = str(meta.get("subject") or ""), row["content"] or ""
    combined = subject + "\n" + text
    checks = (
        ("sender", lambda: is_sepay_sender(row["source"], meta)),
        ("scope", lambda: not lp._eligible(row, chats, own, lq._scope())),
        ("issuer", lambda: not lp._issuer(row, meta, subject)),
        ("empty", lambda: not text.strip()),
        ("too_long", lambda: len(flat(text)) > MAX_TEXT),  # the padding of a flattened HTML letter is not text
        ("login_code", lambda: CODES.search(combined)),
        ("sensitive", lambda: any(rx.search(combined) for rx in (lw.OUTSIDE, lw.SENSITIVE))),
        ("other_payer", lambda: any(rx.search(combined) for rx in (lw.FOREIGN, lw.OTHER_PAYER))
            or "other" in (meta.get("payer"), meta.get("account_owner"))),
        # Work-labelled mail stays closed here even when the card is the owner's.
        ("other_project", lambda: row["project"] != "personal"
            and (load_rules().is_work_project(row["project"]) or bank(row, own) is None)),
    )
    return next((code for code, refused in checks if refused()), None)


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
            if refusal(row, chats, own) is None and (found := bank(row, own)) and same_money(saved, found[0])}


def _amount_pattern(amount: str) -> str:
    """The digits of one sum with any thousands separator: a database prefilter, not a proof of the amount."""
    whole, _, cents = f"{Decimal(amount):.2f}".partition(".")
    head = len(whole) % 3 or 3
    pattern = "[., \u00a0\u202f]?".join([whole[:head], *(whole[i:i + 3] for i in range(head, len(whole), 3))])
    return pattern + ("[.,]" + cents.rstrip("0") if cents.rstrip("0") else "")


def _holds(row: Row, saved: Row, chats: set[str], own: frozenset[str]) -> bool:
    """The letter itself names this purchase: a confirmed receipt amount or an own-card bank notice."""
    if any(item["classification"] == "receipt" and same_money(saved, item)
           for item in letter_extract.extract(row, chats, own)):
        return True
    return bool((found := bank(row, own)) and same_money(saved, found[0]))


async def _unindexed(saved: Row, own: frozenset[str], at: datetime, known: set[int],
                     sizes: Counter[str]) -> set[int] | None:
    """Personal letters of these days that hold the purchase but have no money index row.

    The index is filled by backfills, not when a letter arrives, while Finance reviews the letters themselves.
    A letter that is scanned and not taken is counted by an impersonal code. None: too many letters to read."""
    stmt = (select(*_columns()).where(*_scope(), E.project == "personal",
                                      E.occurred_at >= at - timedelta(days=4), E.occurred_at < at + timedelta(days=5),
                                      E.content_text.regexp_match(_amount_pattern(saved["amount"])))
            .order_by(E.id).limit(SCAN + 1))
    async with get_session() as db:
        rows = [dict(v) for v in (await db.execute(stmt)).mappings()]
    sizes["scanned"] += len(rows)
    if len(rows) > SCAN:
        return None
    chats = await repo.work_chats()
    found: set[int] = set()
    for row in rows:
        if row["id"] in known:
            continue
        if _holds(row, saved, chats, own):
            found.add(row["id"])
        else:
            sizes["unmatched_" + (refusal(row, chats, own) or "money")] += 1
    return found


async def near_ids(saved: Row, own: frozenset[str], sizes: Counter[str] | None = None) -> set[int] | None:
    """Amount/currency/date only find candidates, never prove. Refuse an overfull group."""
    sizes = Counter() if sizes is None else sizes
    if not lq.enabled():
        return None
    at = datetime.fromisoformat(saved["day"])
    stmt = (select(M.event_id).join(E, E.id == M.event_id).where(*_scope(), E.project == "personal",
            M.amount == Decimal(saved["amount"]), func.upper(M.currency) == saved["currency"],
            M.occurred_at >= at - timedelta(days=4), M.occurred_at < at + timedelta(days=5))
            .distinct().order_by(M.event_id).limit(LIMIT + 1))
    async with get_session() as db:
        ids = set((await db.execute(stmt)).scalars())
    sizes["indexed"] += len(ids)
    misfiled = await _misfiled(saved, own, at)
    if misfiled is None:
        return None
    sizes["misfiled"] += len(misfiled)
    ids |= misfiled
    letters = await _unindexed(saved, own, at, ids, sizes)
    if letters is None:
        return None
    sizes["unindexed"] += len(letters)
    ids |= letters
    return ids if len(ids) <= LIMIT else None


async def read(ids: set[int], own: frozenset[str]) -> tuple[dict[int, Row], dict[int, str]]:
    """Exactly these IDs and the code of each refusal. No broad search or attachments; work/hidden mail stays out."""
    if not ids or len(ids) > LIMIT or not lq.enabled():
        return {}, {}
    stmt = select(*_columns()).where(*_scope(), E.id.in_(ids))
    async with get_session() as db:
        found = [dict(v) for v in (await db.execute(stmt)).mappings()]
    chats = await repo.work_chats()
    refused = dict.fromkeys(ids, "not_permitted") | {row["id"]: refusal(row, chats, own) for row in found}
    return ({row["id"]: row for row in found if refused[row["id"]] is None},
            {n: code for n, code in refused.items() if code})


async def sources(ids: set[int], own: frozenset[str]) -> dict[int, Row]:
    return (await read(ids, own))[0]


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


def receipt_view(row: Row) -> str:
    return visible(body(row))


def has_amount(text: str, saved: Row) -> bool:
    return any(parse_money(m) == (saved["currency"], Decimal(saved["amount"])) for m in MONEY.finditer(text))
