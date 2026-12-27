"""Jobs that used up their attempts: the numbers for the one card of `stuck_signal`, never the content."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import literal_column, select, text
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.limits import why
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.wake import FAILED

# Written as in the partial index of migration 137, otherwise Postgres reads every job.
IS_FAILED = text("body->>'state' = 'failed'")
FAILED_AT = literal_column("body->>'failed_at'")
REVISIT = "revisit_failed"


async def find_failed(now: datetime, scan: timedelta) -> list[Row]:
    """`mark` names one failure, not the input: after a manual retry the next failure is a new signal."""
    async with get_session() as db:
        rows = (await db.execute(select(Item.kind, Item.id, Item.body).where(
            Item.kind.in_((jobs.INPUT, jobs.DELIVERY)), IS_FAILED,
            jobs.stamp(now - scan) <= FAILED_AT))).all()
        receipts = {key: body or {} for key, body in await db.execute(select(Item.id, Item.body).where(
            Item.kind == repo.RECEIPT, Item.id.in_([key for kind, key, _ in rows if kind == jobs.INPUT])))}
    found = []
    for kind, key, body in rows:
        # Another handler or a person may have decided the input after its attempts ended.
        # A repeated reading works on a decided input, its question is still open.
        again = kind == jobs.INPUT and bool(body.get("revisit"))
        if kind == jobs.INPUT and not again and receipts.get(key, {}).get("decision", "pending") != "pending":
            continue
        delivery = kind == jobs.DELIVERY
        # A stalled recognition was signalled by its number an hour after the input came.
        mark = key if body.get("failed_why") == why("media") else f"{kind}:{key}@{body['failed_at']}"
        found.append({"id": key, "mark": mark,
                      "stage": "delivery_failed" if delivery else REVISIT if again else FAILED,
                      "name": f"карточка {body.get('task')}" if delivery else f"№{key}",
                      "why": body.get("failed_why"),
                      "age_s": int((now - datetime.fromisoformat(body["failed_at"])).total_seconds())})
    return sorted(found, key=lambda item: -item["age_s"])
