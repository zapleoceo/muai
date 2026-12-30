"""All of a long brief: who gets it from the history of the card, in the console too."""
import pytest
from console_kit import client, console_app
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.full_brief import ACTION, HEAD, WRITER, whole_step
from vera_shared.office.full_brief import legacy_card_step as card_step
from vera_shared.room.task_card import read_card
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio
BRIEF = "Показать поле в отчёте. " * 120 + "Проверка в проде: password=hunter2secret открыть экран."


async def card(room="main", *, step=None, project="Vera"):
    async with get_session() as db:
        db.add(RoomTaskRow(room=room, task_id="c", title="Отчёт", created_by=WRITER, project=project,
                           next_action=step or card_step(BRIEF)))


async def entry(room="main", **changes):
    async with get_session() as db:
        await record_event(db, **{"room": room, "task_id": "c", "kind": "metadata_updated", "agent": WRITER,
                                  "source_kind": "service", "text": BRIEF, "data": {"action": ACTION}, **changes})


async def seen(room="main"):
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (room, "c"))
        whole = await whole_step(db, room, "c", row.next_action)
    shown = (await read_card(room=room, task_id="c", events=1))["task"].get("full_brief")
    assert shown == (whole if whole != row.next_action else None)
    return whole


async def test_the_same_number_in_another_room_gets_nothing(sqlite_db):
    await card()
    await entry()
    await card("second")
    async with get_session() as db:  # the document of PM knows the number only
        db.add(ConsoleStudioItemRow(kind="office_pm", id="c", body={"brief": BRIEF}))
    assert await seen() == BRIEF and await seen("second") == card_step(BRIEF)


@pytest.mark.parametrize("changes", [{"source_kind": "human"}, {"agent": "claude"}, {"data": {"action": "note"}},
                                     {"kind": "progress"}])
async def test_only_the_entry_of_the_service_counts(sqlite_db, changes):
    await card()
    await entry(**changes)
    assert await seen() == card_step(BRIEF)


async def test_a_card_written_by_hand_with_the_same_first_line_gets_nothing(sqlite_db):
    step = HEAD + "Другое поручение…"
    await card(step=step)
    assert await seen() == step
    await entry()
    assert await seen() == step


async def test_a_move_to_another_project_keeps_the_brief(sqlite_db):
    await card()
    await entry()
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "c"))).project = "aibroker"
    assert await seen() == BRIEF


async def test_the_console_card_has_the_whole_brief_masked(sqlite_db):
    await card()
    async with client(console_app()) as c:
        assert (await c.get("/console/api/tasks/main/c")).json()["full_brief"] is None
        await entry()
        body = (await c.get("/console/api/tasks/main/c")).json()
    assert "Проверка в проде" in body["full_brief"] and "открыть экран" in body["full_brief"]
    assert "hunter2secret" not in str(body) and "Проверка в проде" not in body["item"]["next_step"]
