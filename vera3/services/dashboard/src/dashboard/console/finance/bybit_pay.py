"""Observed Bybit Pay funding debits: evidence, not expense postings.

The official funding history provides asset movements, not a Pay order status,
fiat amount, or a common Pay order identifier. Only the narrowly observed
Purchase/OUT source is a review candidate. Other funding movements remain outside.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Numeric, text
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.finance.repo import Operation

from dashboard.console.finance import bybit, ledger, letter_decisions
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
PREFIX = "bybit-pay-funding:"
KEY = "pay-"
CHANNEL = "Bybit Pay"
REASON = ("Списание в Funding Account. Проверьте успешный платёж в Bybit Pay, его получателя и сумму в фиате. "
          "Источник не подтверждает статус QR или общую связь; без сверки не учитывайте как расход.")
LIMIT = 2000


def parse(row: dict) -> Operation | None:
    """Return only a recorded debit with the exact observed provider labels.

    The current authenticated key scopes the source id; no account identifier,
    raw provider cursor, recipient or fabricated order status is saved.
    """
    if not isinstance(row, dict):
        raise ValueError("invalid funding history row")
    if (row.get("showBusiType") != "fundingAccountRecordBybitpay" or row.get("showBusiTypeEn") != "Bybit Pay"
            or row.get("descriptionEn") != "Purchase" or row.get("ioDirection") != "O"):
        return None
    scope, ref = bybit.account_scope(), row.get("currcCursor")
    if not scope or not isinstance(ref, str) or not ref.strip() or len(ref) > 512:
        raise ValueError("missing scoped funding identity")
    currency = row.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z0-9]{2,16}", currency):
        raise ValueError("invalid funding currency")
    amount = Decimal(str(row["txnAmt"])).copy_abs()
    seconds = int(str(row["createTime"]))
    if (not amount.is_finite() or not 0 < amount < Decimal("1e15")
            or amount.normalize().as_tuple().exponent < -8 or not 0 < seconds < 10**11):
        raise ValueError("invalid funding debit")
    moment = datetime.fromtimestamp(seconds, UTC)
    digest = hashlib.sha256(json.dumps([scope, ref], separators=(",", ":")).encode()).hexdigest()
    # Existing transaction_log is explicitly outside fin_postings. Do not
    # promote this movement to withdrawal/card or count the Earn counterpart.
    return Operation(external_hash=PREFIX + digest, op_type="transaction_log", at=moment,
                     day=moment.astimezone(st.TZ).date(), amount=-amount, currency=currency,
                     description="Bybit Pay · Funding Purchase",
                     raw={"showBusiType": "fundingAccountRecordBybitpay", "showBusiTypeEn": "Bybit Pay",
                          "descriptionEn": "Purchase", "ioDirection": "O"})


def _candidate(row: dict) -> dict:
    proof = row["external_hash"]
    key = KEY + proof.removeprefix(PREFIX)
    moment = row["at"]
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    amount = format(abs(Decimal(str(row["amount"]))), "f")
    return {"id": key, "source": CHANNEL, "day": str(row["day"]), "currency": row["currency"],
            "amount": amount, "kind": "unknown", "title": "Bybit Pay · списание",
            "account": "Bybit", "payer": "unknown", "account_owner": "unknown", "classification": "unverified",
            "merchant": {"name": "", "category": "", "id": "", "scope": "", "mixed": False},
            "reason": REASON, "preview": moment.astimezone(st.TZ).strftime("Funding · %d.%m.%Y %H:%M:%S"),
            "proof": proof, "evidence": [key], "monthly_hint": False}


async def _read(scope: str, *, key: str | None = None, start: date | None = None,
                end: date | None = None) -> list[dict[str, Any]]:
    if not scope:
        return []
    params: dict = {"ref": "bybit:" + scope, "prefix": PREFIX + "%", "limit": LIMIT + 1}
    sql = ("SELECT t.external_hash, t.at, t.day, t.amount, t.currency"
           " FROM fin_transactions t JOIN fin_accounts a ON a.id=t.account_id"
           " WHERE a.provider_ref=:ref AND t.op_type='transaction_log' AND t.external_hash LIKE :prefix")
    if key is not None:
        if not re.fullmatch(r"pay-[0-9a-f]{64}", key):
            return []
        sql += " AND t.external_hash=:hash"
        params.update(hash=PREFIX + key.removeprefix(KEY), limit=1)
    elif start is not None and end is not None:
        sql += " AND t.day>=:start AND t.day<:end"
        params.update(start=start, end=end)
    else:
        return []
    stmt = text(sql + " ORDER BY t.at DESC, t.id DESC LIMIT :limit").columns(at=DateTime(timezone=True), amount=Numeric(38, 8))
    async with get_session() as db:
        return [dict(row) for row in (await db.execute(stmt, params)).mappings()]


async def proposal(key: str) -> dict | None:
    found = await _read(bybit.account_scope(), key=key)
    if not found:
        return None
    item = _candidate(found[0])
    return {**item, "excerpt": f"{item['amount']} {item['currency']} · {REASON}"}


async def append_review(page: dict, month: str, rows: list[dict], scope: str) -> dict:
    first, last = ledger.period(month)
    try:
        found = await _read(scope, start=first, end=last)
    except SQLAlchemyError as exc:
        # Existing Card/letter review remains available if history tables are unavailable.
        # /bybit/history separately reports completeness as unknown.
        log.warning("Bybit Pay evidence unavailable: %s", type(exc).__name__)
        return page
    existing = {r["id"]: r for r in rows}
    known = letter_decisions.known_signatures(rows) | {letter_decisions.signature(r) for r in page["items"]}
    for source in found[:LIMIT]:
        item = _candidate(source)
        old = existing.get(item["id"])
        if old and not old.get("reopened"):
            continue
        signature = letter_decisions.signature(item)
        page["items"].append({**item, "possible_duplicate": signature in known, "rev": old["rev"] if old else 0})
        known.add(signature)
    if found:
        page["channels"].append(CHANNEL)
        page["items"].sort(key=lambda item: item["day"], reverse=True)
    if len(found) > LIMIT:
        page["coverage"].append({"source": CHANNEL, "latest": None, "partial": True,
                                 "gaps": 0, "missing_amount": 0, "unfinished": 1})
    return page
