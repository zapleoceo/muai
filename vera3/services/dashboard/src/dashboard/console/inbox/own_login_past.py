"""One run after the release: devices from past login letters that the owner named his own.

First `ingestor_gmail.sender_backfill --write`: without its `sender_verified` a letter teaches nothing.

python -m dashboard.console.inbox.own_login_past 2026-12-24T17:35 [--write]
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from datetime import datetime

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.inbox import owner_actions
from vera_shared.inbox.runtime_rapid import own_login

# The owner named two laptops and a smartphone.
DEVICES = ("windows-", "mac-", "android-")


async def learn(before: datetime, *, write: bool) -> Counter[str]:
    """Counts by service and device only: addresses and places stay in the database."""
    async with get_session() as db:
        events = list(await db.scalars(select(EventRow).where(
            EventRow.source == "gmail", EventRow.received_at < before,
            EventRow.metadata_["direction"].as_string() == "received",
            EventRow.metadata_["sender_verified"].as_string().in_(own_login.LETTERS),
        ).order_by(EventRow.id)))
    made: Counter[str] = Counter()
    for event in events:
        found = own_login.notice({"source": event.source, "account": event.account, "meta": event.metadata_,
                                  "content": event.content_text})
        if not found or not found.params["device"].startswith(DEVICES):
            continue
        if not write or await owner_actions.learn_login(
                event.id, system=found.system, account=found.account, params=found.params, at=event.received_at):
            made[f"{found.system} {found.params['device']}"] += 1
    return made


if __name__ == "__main__":
    for name, count in sorted(asyncio.run(learn(datetime.fromisoformat(sys.argv[1]), write="--write" in sys.argv)).items()):
        print(count, name)
