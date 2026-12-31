"""Late owner replies enrich existing cards without changing their lifecycle."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from test_owner_reply import incoming, seed
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.runtime_rapid import handover_card, owner_reply
from vera_shared.office.intake_common import office_room


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["open", "done"])
async def test_late_reply_is_preserved_once_without_reopening_or_settling(sqlite_db, status):
    await seed(sqlite_db)
    result = {"importance": 50, "question": "Когда забрать ключи?"}
    async with sqlite_db() as db:
        key = await handover_card.open_card(db, incoming(), result, handover_card.OWNER)
        card = await db.get(RoomTaskRow, (office_room(), key))
        card.status = status
        card.next_action = "Сверить новый факт с контекстом"
        card.note = "История исполнителя"
        card.refs = [*card.refs, {"kind": "doc", "ref": "retained-evidence"}]
        original_refs = list(card.refs)
        await db.flush()
        result["_owner_reply_event"] = await owner_reply.find(db, incoming())
        for _ in range(2):
            assert await handover_card.open_card(db, incoming(), result, handover_card.OWNER) == key
        await db.flush()
        assert card.refs == [*original_refs, {"kind": "event", "ref": "2"}]
        assert card.status == status
        assert card.next_action == "Сверить новый факт с контекстом"
        assert card.note == "История исполнителя"
        events = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == "metadata_updated")))
        linked = [event for event in events if (event.data or {}).get("owner_reply_event") == 2]
        assert len(linked) == 1
        assert linked[0].data["event_id"] == 1
        assert "не подтверждает завершение" in linked[0].text
