"""One run after the release: check the sender of past login letters by the same rule as for new mail.

python -m ingestor_gmail.sender_backfill 2026-12-24T17:35 [--write]
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from datetime import datetime

import httpx
from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.inbox.owner_actions import LOGIN_SENDERS
from vera_shared.ingest.gmail_ids import message_id

from ingestor_gmail.gmail_api import fetch_headers
from ingestor_gmail.reingest_run import MessageFetcher
from ingestor_gmail.sender_proof import verified_sender

HEADERS = ("From", "Authentication-Results")


async def verify(before: datetime, *, write: bool) -> Counter[str]:
    """Counts only. A letter that Gmail no longer has or did not confirm stays unverified."""
    sender = EventRow.metadata_["from"].as_string()
    async with get_session() as db:
        events = list(await db.scalars(select(EventRow).where(
            EventRow.source == "gmail", EventRow.received_at < before,
            EventRow.metadata_["direction"].as_string() == "received",
            EventRow.metadata_["sender_verified"].as_string().is_(None),
            or_(*(sender.contains(f"@{domain}") for domain in LOGIN_SENDERS)),
        ).order_by(EventRow.id)))
    fetcher, made = MessageFetcher(), Counter[str]()
    async with httpx.AsyncClient(timeout=30) as client:
        for event in events:
            token, mid = await fetcher.token(event.account), message_id(event.account, event.source_event_id)
            msg = await fetch_headers(client, token, mid, HEADERS) if token and mid else None
            domain = verified_sender(msg.get("payload", {})) if msg else None
            made[domain or ("not confirmed" if msg else "not read")] += 1
            if domain and write:
                async with get_session() as db:
                    row = await db.get(EventRow, event.id, with_for_update=True)
                    if row:
                        row.metadata_ = {**(row.metadata_ or {}), "sender_verified": domain}
    return made


if __name__ == "__main__":
    for name, count in sorted(asyncio.run(verify(datetime.fromisoformat(sys.argv[1]), write="--write" in sys.argv)).items()):
        print(count, name)
