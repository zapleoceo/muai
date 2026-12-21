"""Real admission, passport, pickup and reconnect on the same developer card."""
from types import SimpleNamespace

import pytest
from vera_mcp import room_enrollment as entry
from vera_mcp import room_task_tools as tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_mcp.room_admission import require_executor
from vera_mcp.room_passport import room_executor_report
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.source_kind import AGENT, writing_as


@pytest.mark.asyncio
async def test_returning_developer_finishes_before_next_pickup(sqlite_db):
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={CLIENT_SCOPE_KEY: "claude"})))
    async with sqlite_db() as db:
        for key in ("first", "second"):
            db.add(RoomTaskRow(room="main", task_id=key, created_by="dot", project="Office",
                               responsible="Server_Dispatcher", auto_pickup=True))
        await db.commit()

    async def enter(resume=None):
        card = await entry.room_executor_register(ctx=ctx, model="sample-1", label="Dev Test",
                                                  session="desk", resume=resume)
        assert card["next_step"] == "room_rules_ack"
        rules = card["rules"]
        handle = card["instance"]
        accepted = await entry.room_rules_ack(ctx, handle, rules["version"], rules["sha256"])
        assert accepted["next_step"] == "room_executor_report"
        assert (await pickup(ctx=ctx, instance=handle))["required"] == "room_executor_report"
        result = await room_executor_report(ctx=ctx, instance=handle)
        assert result["next_step"] == "room_task_next" and result["pm_briefing"]
        return card

    pickup = require_executor(tools.room_task_next)
    with writing_as(AGENT):
        first = await enter()
        args = {"ctx": ctx, "instance": first["instance"], "session": "desk"}
        started = await pickup(**args)
        assert started["action"] == "claimed"
        task = started["task"]
        key = task["task_id"]
        assert (await pickup(**args))["action"] == "continue"
        await tools.room_task_progress(ctx=ctx, task_id=key, instance=first["instance"],
                                       fencing_token=task["fencing_token"], result="Проверили исходные данные")
        returned = await enter(first["instance"])
        assert first["instance_id"] == returned["instance_id"]
        args["instance"] = returned["instance"]
        resume = await pickup(**args)
        assert resume["action"] == "rebind" and resume["task_id"] == key
        rebound = await require_executor(tools.room_task_claim)(**args, task_id=key)
        assert rebound["task"]["fencing_token"] > task["fencing_token"]
        assert (await pickup(**args))["task"]["task_id"] == key
        await tools.room_task_release(ctx=ctx, task_id=key, instance=returned["instance"],
                                      fencing_token=rebound["task"]["fencing_token"], status="done",
                                      note="Проверка завершена", owner_result="Сверили данные в карточке.")
        another = await pickup(**args)
        assert another["action"] == "claimed" and another["task"]["task_id"] != key
