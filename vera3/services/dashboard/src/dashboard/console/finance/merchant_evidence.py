"""Recover payment proof for earlier journal rows from allowed messages."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import String, cast, or_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.inbox import event_repo as repo

from dashboard.console.finance import bidv, letter_read, merchant_payment
from dashboard.console.finance.letter_query import _scope, query


async def fields(rows: list[dict]) -> dict[str, dict[str, str]]:
    old = {r["id"]: r for r in rows if not r.get("archived") and not r.get("reopened") and not r.get("merchant_ref")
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
            if not (saved := old.get(item["id"])) or not (data := merchant_payment.fields(item)):
                continue
            if (saved["kind"] == item["kind"] and saved["currency"] == item["currency"]
                    and Decimal(saved["amount"]) == Decimal(item["amount"])
                    and saved.get("card") in (None, "", item["card"])):
                result[item["id"]] = {**data, "card": item["card"]}
    return result
