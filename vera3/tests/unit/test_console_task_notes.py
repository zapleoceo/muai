"""Owner remarks reach the existing Room history without resuming work."""
import pytest
from console_kit import client, console_app, seed_tasks
from sqlalchemy import func, select
from test_room_passport_poll import ctx
from vera_mcp.room_task_tools import room_task_history
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.delivery import selection
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CARD = "/console/api/tasks/main/T-held"
NOTE = {"text": "Проверить отступы\nhttps://example.org/mockup <b>текст</b>", "client_id": "a" * 32}


async def _snapshot(sqlite_db, now):
    presence = await selection.presence(now)
    async with sqlite_db() as db:
        rows = (await db.execute(select(RoomTaskRow.__table__).order_by(RoomTaskRow.task_id))).all()
        messages = await db.scalar(select(func.count()).select_from(RoomMessageRow))
        studio = await db.scalar(select(func.count()).select_from(ConsoleStudioItemRow))
        return rows, messages, studio, presence


async def test_add_note_to_paused_card(sqlite_db, monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")
    await seed_tasks()
    app = console_app()
    async with client(app) as c:
        assert (await c.post(CARD + "/actions/pause", json={"reason": "стоп"})).status_code == 200
        paused = (await c.get(CARD)).json()
        assert "resume" in paused["actions"]
        before = await _snapshot(sqlite_db, utc_naive_now())
        for _ in range(2):
            assert (await c.post(CARD + "/notes", json=NOTE)).status_code == 200
        conflict = await c.post(CARD + "/notes", json={**NOTE, "text": "другое"})
        assert conflict.status_code == 409
    assert await _snapshot(sqlite_db, utc_naive_now()) == before
    async with client(app) as c:
        card = (await c.get(CARD)).json()
    assert card["actions"] == paused["actions"]
    for key in ("room", "task_id", "state", "next_step", "next_checkpoint_at", "holder"):
        assert card["item"][key] == paused["item"][key]
    assert len(card["events"]) == len(paused["events"]) + 1
    note = card["events"][-1]
    assert note["kind"] == "metadata_updated" and note["agent"] == "owner"
    assert note["text"] == NOTE["text"] and note["data"]["owner_note_id"]
    history = await room_task_history("T-held", ctx=ctx("claude"))
    assert [e["text"] for e in history["events"] if e["id"] == note["id"]] == [NOTE["text"]]


async def test_note_requires_owner_origin_and_exact_target(sqlite_db):
    await seed_tasks()
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(CARD)).status_code == 401
        assert (await c.post(CARD + "/notes", json=NOTE)).status_code == 401
    async with client(app) as c:
        foreign = await c.post(CARD + "/notes", json=NOTE, headers={"origin": "https://evil.example"})
        assert foreign.status_code == 403
        for path in ("other/T-held", "main/missing"):
            assert (await c.post(f"/console/api/tasks/{path}/notes", json=NOTE)).status_code == 404
        for invalid in ({"text": "   "}, {"client_id": ""}, {"status": "open"}, {"text": "x" * 200_001}):
            assert (await c.post(CARD + "/notes", json={**NOTE, **invalid})).status_code == 422
    async with sqlite_db() as db:
        assert not await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.text == NOTE["text"]))
