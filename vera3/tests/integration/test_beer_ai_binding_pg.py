"""A project override applies to the bound Telegram group and only to the current batch."""
from __future__ import annotations

import pytest
from sqlalchemy import delete, select
from test_triage_group_batch_pg import pg_db, pytestmark  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
@pytest.mark.usefixtures("pg_db")
async def test_owner_group_assignment_and_revocation() -> None:
    from brain_triage.project_override import apply_project_override

    peer = -1004212345678
    cases = [
        ("linked", peer, "group", "userbot"),
        ("private", 4212345678, "private", "userbot"),
        ("secondary", peer, "group", "tg:other"),
        ("neighbour", peer - 1, "group", "userbot"),
        ("untouched", peer, "group", "userbot"),
    ]
    async with get_session() as db:
        db.add(ProjectMembershipRow(project="beer-ai", kind="chat", key="4212345678", source="owner:beer-ai"))
        events = [
            EventRow(source="telegram", source_event_id=tag, account=account, project="other",
                     content_text="BEER AI", occurred_at=utc_naive_now(), triage_status="done",
                     metadata_={"chat_id": chat, "chat_kind": kind})
            for tag, chat, kind, account in cases
        ]
        db.add_all(events)
        await db.flush()
        ids = [row.id for row in events[:-1]]
    await apply_project_override(ids)
    await apply_project_override(ids)
    async with get_session() as db:
        result = await db.execute(select(EventRow.source_event_id, EventRow.project))
        assert dict(result.tuples().all()) == {k: "beer-ai" if k == "linked" else "other" for k, *_ in cases}
        await db.execute(delete(ProjectMembershipRow).where(ProjectMembershipRow.project == "beer-ai"))
    await apply_project_override(ids)
    async with get_session() as db:
        assert set(await db.scalars(select(EventRow.project))) == {"other"}
