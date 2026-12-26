"""Desktop timeline does not infer work from heartbeat or share private event payloads."""
from datetime import timedelta

import pytest
from dashboard.console.overview import overview
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_timeline_per_session_cap_visibility_and_window(sqlite_db):
    client = await register_instance(principal="codex", session="active")
    now = utc_naive_now()
    async with sqlite_db() as db:
        inst = await db.get(Instance, client["instance_id"])
        inst.created_at = now - timedelta(minutes=50)
        for key in ("normal", "SIN-123", "excluded"):
            db.add(Task(room="main", task_id=key, title="title-" + key, created_by="codex", status="open"))
        await db.flush()
        for i in range(45):
            db.add(Event(room="main", task_id="normal" if i else "SIN-123", kind="progress",
                         agent="codex", session="active", at=now - timedelta(seconds=i), text="not for display"))
        for agent, minutes in [("codex", 61), ("codex", 51), ("another", 0), ("codex", -5)]:
            db.add(Event(room="main", task_id="excluded", kind="claimed", agent=agent, session="active",
                         at=now - timedelta(minutes=minutes)))
    reg, = (await overview()).registrations
    assert len(reg.activity) == 40
    assert all(p.task_id == "normal" for p in reg.activity[:-1])
    last = reg.activity[-1]
    assert last.title == "Рабочая задача" and last.task_id is None and last.room is None
    assert "not for display" not in reg.model_dump_json()
    assert "SIN-123" not in reg.model_dump_json()
    async with sqlite_db() as db:
        inst = await db.get(Instance, client["instance_id"])
        inst.last_seen_at = now - timedelta(minutes=5)
    assert not (await overview()).registrations[0].activity


@pytest.mark.asyncio
async def test_broker_calls_do_not_inflate_developer_count(sqlite_db):
    from vera_shared.db.models import UsageLogRow

    async with sqlite_db() as db:
        for tool, age in [("finance", 1), ("finance", 65), ("unknown", 1)]:
            db.add(UsageLogRow(provider="broker", model="test", capability="chat", success=False,
                               created_at=utc_naive_now() - timedelta(minutes=age), meter={"agent": tool, "served": f"{tool}-served"}))
    result = await overview()
    assert not result.registrations
    role, = result.role_activity
    point, = role.activity
    assert role.model == "finance-served"
    assert role.role == "finance" and point.kind == "error" and point.task_id is None


@pytest.mark.asyncio
async def test_role_model_matches_latest_point_even_when_receipts_arrive_out_of_order(sqlite_db):
    from vera_shared.db.models import UsageLogRow

    now = utc_naive_now()
    async with sqlite_db() as db:
        for minutes, tool, served, success in [
            (1, "dispatcher", "sonnet-actual", True),
            (8, "dispatcher", "opus-older", False),
            (2, "translate", "gemini-actual", True),
            (10, "translate", "haiku-older", False),
        ]:
            db.add(UsageLogRow(provider="broker", model="requested", capability="chat", success=success,
                               created_at=now - timedelta(minutes=minutes), meter={"agent": tool, "served": served}))
            await db.flush()
    roles = {role.role: role for role in (await overview()).role_activity}
    for name, model in [("secretary", "sonnet-actual"), ("translator", "gemini-actual")]:
        role = roles[name]
        assert role.model == model
        assert [point.kind for point in role.activity] == ["error", "done"]
