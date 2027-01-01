"""Recover payment proof for earlier journal rows from allowed messages."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import String, cast, or_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.inbox import event_repo as repo

from dashboard.console.finance import bidv, letter_read
from dashboard.console.finance.letter_query import _scope, query
from dashboard.console.finance.letter_words import ISSUED

PAYMENT_FIELDS = ("merchant_ref", "merchant_side", "card")


async def fields(rows: list[dict]) -> dict[str, dict[str, str]]:
    old = {r["id"]: r for r in rows if not r.get("archived") and not r.get("reopened")
           and not all(r.get(key) for key in PAYMENT_FIELDS)
           and r.get("kind") in ("expense", "refund") and r["id"].startswith("evt-")}
    if not old or not _scope():
        return {}
    label = merchant_payment.EVIDENCE_LABEL
    exact_source = or_(E.content_text.regexp_match(label), cast(E.content_extra["attachments"], String).regexp_match(label))
    stmt = query().where(E.id.in_({int(key.split("-")[1]) for key in old}), exact_source)
    async with get_session() as db:
        events = (await db.execute(stmt)).mappings().all()
    if not events:
        return {}
    found = await letter_read._read_letters(events, await repo.work_chats(), bidv.owned(rows))
    result = {}
    for items in found.values():
        for item in items:
            if not (saved := old.get(item["id"])) or not all(item.get(key) for key in PAYMENT_FIELDS):
                continue
            proof = {key: item[key] for key in PAYMENT_FIELDS}
            issuer = saved.get("proof") or ""
            if (saved["kind"] == item["kind"] and saved["currency"] == item["currency"]
                    and Decimal(saved["amount"]) == Decimal(item["amount"])
                    and (not issuer.startswith(ISSUED) or issuer == item.get("proof"))
                    and all(saved.get(key) in (None, "", value) for key, value in proof.items())):
                result[item["id"]] = proof
    return result
