"""A silent Room listener receives a nudge, never an implicit lease or task content."""
import pytest
from test_office_silent_listener import SESSION, _register
from test_room_passport_poll import ctx
from vera_mcp.room_inbox_wait import room_inbox_wait
from vera_mcp.room_task_tools import room_task_next
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.source_kind import AGENT, writing_as


@pytest.mark.asyncio
async def test_wait_nudges_once_without_claim(sqlite_db, monkeypatch):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        args = {"instance": handle, "session": SESSION, "timeout_s": 1}
        async with sqlite_db() as db:
            db.add(RoomTaskRow(room="main", task_id="hidden-key", created_by="dot", title="private contents",
                               auto_pickup=True, project="Office", responsible="Server_Dispatcher"))
            await db.commit()
        result = await room_inbox_wait(ctx(), **args)
        assert result["next_step"] == "room_task_next" and result["work_hint"]
        assert not result["timed_out"] and not result["messages"]
        assert "private contents" not in str(result) and "hidden-key" not in str(result)
        async with sqlite_db() as db:
            assert not (await db.get(RoomTaskRow, ("main", "hidden-key"))).lease_holder
        assert (await room_inbox_wait(ctx(), **args))["timed_out"]
        claimed = await room_task_next(ctx(), instance=handle, session=SESSION)
        assert claimed["task"]["task_id"] == "hidden-key" and claimed["action"] == "claimed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["blocked", "busy", "wrong_session"])
async def test_no_false_wakeup(sqlite_db, monkeypatch, mode):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        async with sqlite_db() as db:
            db.add(RoomTaskRow(room="main", task_id="available", created_by="dot", project="Office",
                               auto_pickup=True, depends_on=["missing"] if mode == "blocked" else []))
            await db.commit()
        if mode == "busy":
            await room_task_next(ctx(), instance=handle, session=SESSION)
            async with sqlite_db() as db:
                db.add(RoomTaskRow(room="main", task_id="another", created_by="dot", project="Office",
                                   auto_pickup=True))
                await db.commit()
        session = SESSION if mode != "wrong_session" else "Other"
        result = await room_inbox_wait(ctx(), instance=handle, session=session, timeout_s=1)
        assert result["timed_out"] and "work_hint" not in result


def test_cli_does_not_discard_server_hint(tmp_path):
    from test_room_poll import URL, Clock, _script, rp

    clock, calls = Clock(), []
    response = {"messages": [], "next_step": "room_task_next", "work_hint": "check"}
    code, result = rp.poll(URL, "t", 5, 60, instance="mine", rules_path=tmp_path / "unused",
                           call=_script([response], clock, calls), sleep=clock.sleep, clock=clock)
    assert code == rp.EXIT_OK and result == response and len(calls) == 1
