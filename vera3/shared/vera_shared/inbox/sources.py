"""EventsSource: все коннекторы Веры через таблицу events (их же видит триггер 087)."""

from __future__ import annotations

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.inbox.contracts import InboxCandidate

THREAD_KEYS = ("chat_id", "thread_id", "meeting_id", "session_id")


def thread_key(source: str, account: str | None, meta: dict | None) -> str | None:
    for key in THREAD_KEYS:
        value = (meta or {}).get(key)
        if value not in (None, ""):
            return f"{source}:{account or ''}:{key}:{value}"[:255]
    return None


class EventsSource:
    # cursor = events.id: id grows monotonically, occurred_at does not for backfilled history.
    name = "events"

    def __init__(self, sources: tuple[str, ...]) -> None:
        self._sources = sources

    async def pull(self, after_cursor: int, limit: int = 100) -> list[InboxCandidate]:
        stmt = (
            select(E.id, E.source, E.account, E.received_at, E.occurred_at, E.metadata_)
            .where(
                E.id > after_cursor, E.source.in_(self._sources), E.triage_status != HIDDEN_STATUS
            )
            .order_by(E.id)
            .limit(limit)
        )
        async with get_session() as s:
            rows = (await s.execute(stmt)).all()
        return [
            InboxCandidate(
                source_kind="event",
                source_ref=str(r.id),
                cursor=r.id,
                source=r.source,
                account=r.account,
                received_at=r.received_at,
                occurred_at=r.occurred_at,
                thread_key=thread_key(r.source, r.account, r.metadata_),
            )
            for r in rows
        ]
