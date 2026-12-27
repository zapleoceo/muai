"""Dashboard endpoint for requesting an independent inbox reread."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select, text
from vera_shared.db import studio_state as st
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import jobs, live_dispatcher
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.runtime_rapid import revisits
from vera_shared.inbox.runtime_rapid.reread import _snapshot
from vera_shared.inbox.runtime_rapid.reread import complete as complete
from vera_shared.inbox.runtime_rapid.reread import current as current
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now


async def revisit_open() -> dict:
    counts = {"queued": 0, "pending": 0, "skipped": 0}
    async with st.atomic(), st._use() as db:
        cfg = await st.find("inbox", "config") or {}
        if (not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused")
                or (await live_dispatcher.read_state(db))["owner_paused"]):
            raise HTTPException(409, "Быстрый разбор приостановлен")
        chats = await revisits._chats(db)
        rows = list(await db.scalars(select(Item.body).where(
            Item.kind == KIND, Item.body["room"].as_string() == office_room(),
            Item.body["status"].as_string() == "open").order_by(Item.id)))
        stamp = jobs.stamp(utc_naive_now())
        for body in rows:
            previous = body.get("revisit") or {}
            if previous.get("state") == "queued":
                counts["pending"] += 1
                continue
            locked = await revisits._lock_target(db, body)
            if locked:
                job, row, item = locked
                snapshot = await _snapshot(db, row, body, chats)
                if snapshot and (previous.get("key") != snapshot[0]["key"] or previous.get("state") == "skipped"):
                    revisits._queue(db, item, job, snapshot[0], stamp)
                    counts["queued"] += 1
                    continue
            counts["skipped"] += 1
        if counts["queued"] and db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_notify('inbox_dispatch', '')"))
    return counts
