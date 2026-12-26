"""Имя исполнителя от владельца: передаётся при каждом входе в Офис и показывается в пульте."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from sqlalchemy import select
from vera_mcp import office_executor_tools as tools
from vera_mcp import room_enrollment, room_instance_tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_shared.db.models_office_registry import (
    OfficeExecutorEventRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_keys import (
    MAX_CLIENT_INFO_KEYS,
    RECOVERY_KEY,
    SESSION_KEY,
)


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _row(sqlite_db, instance_id: str) -> RoomLeaseInstanceRow:
    async with sqlite_db() as db:
        q = select(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.instance_id == instance_id)
        return (await db.execute(q)).scalar_one()


@pytest.mark.asyncio
async def test_room_registration_retry_preserves_existing_instance(sqlite_db):
    from mcp.server.mcpserver.exceptions import ToolError
    from vera_shared.room import tasks

    register = next(f for f in room_instance_tools.INSTANCE_TOOLS if f.__name__ == "room_executor_register")
    ctx = _ctx("dot")
    first = await register(ctx, model="Model 2", label="Laptop Dev", session="chat-1")
    held = await tasks.claim(room="main", task_id="retry-test", agent="dot", title="Test",
                             lease_seconds=600, instance=first["instance"], session="chat-1")
    with pytest.raises(ToolError, match="registration_conflict.*resume") as error:
        await register(ctx, model="Model 2", label="laptop  DEV", session="chat-1")
    assert first["instance"] not in str(error.value)
    async with sqlite_db() as db:
        assert list(await db.scalars(select(RoomLeaseInstanceRow.instance_id))) == [first["instance_id"]]
    resumed = await register(ctx, model="Model 2", session="chat-1", resume=first["instance"])
    assert resumed["resumed"] and resumed["instance_id"] == first["instance_id"]
    assert resumed["epoch"] == first["epoch"] + 1
    rebound = await tasks.claim(room="main", task_id="retry-test", agent="dot", lease_seconds=600,
                                instance=resumed["instance"], session="chat-1")
    assert rebound["holder_instance"] == held["holder_instance"] == first["instance_id"]
    assert rebound["fencing_token"] > held["fencing_token"]
    other = await register(_ctx("claude"), model="Model 2", label="Laptop Dev", session="chat-1")
    assert other["instance_id"] != first["instance_id"]


@pytest.mark.asyncio
async def test_a_taken_name_never_refuses_the_entry(sqlite_db):
    first = await register_instance(principal="dot", label="Финансы", session="chat-1")
    second = await register_instance(principal="dot", label="финансы", session="chat-2")
    nameless = await register_instance(principal="dot", label="Финансы", check_display_name=True)
    assert (await _row(sqlite_db, first["instance_id"])).label == "Финансы"
    assert (await _row(sqlite_db, second["instance_id"])).label == "финансы"
    # без метки подпись служит адресом, поэтому чужая не записывается
    assert (await _row(sqlite_db, nameless["instance_id"])).label is None


@pytest.mark.asyncio
async def test_every_entry_point_keeps_the_owner_given_name_and_session(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "dot")
    first = await room_instance_tools.room_instance_hello(
        _ctx("dot"), label="Acer Broker", session="Acer_Broker")
    row = await _row(sqlite_db, first["instance_id"])
    assert (row.label, row.client_info[SESSION_KEY]) == ("Acer Broker", "Acer_Broker")

    again = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", resume=first["instance"])
    row = await _row(sqlite_db, first["instance_id"])
    assert row.label == "Acer Broker"
    named = {k: v for k, v in row.client_info.items() if k != RECOVERY_KEY}
    assert named == {"executor_model": "gpt-6.1", SESSION_KEY: "Acer_Broker"}

    resumed = await room_instance_tools.room_instance_hello(
        _ctx("dot"), resume=again["instance"], session="acer_broker")
    row = await _row(sqlite_db, first["instance_id"])
    named = {k: v for k, v in row.client_info.items() if k != RECOVERY_KEY}
    assert named == {"executor_model": "gpt-6.1", SESSION_KEY: "Acer_Broker"}

    await tools.office_hello(_ctx("dot"), resumed["instance"], "codex", "acer",
                             name="Acer Broker GPT", session="Acer_Broker")
    row = await _row(sqlite_db, first["instance_id"])
    assert (row.label, row.client_info[SESSION_KEY]) == ("Acer Broker GPT", "Acer_Broker")
    await tools.office_hello(_ctx("dot"), resumed["instance"], "codex", "acer")
    assert (await _row(sqlite_db, first["instance_id"])).label == "Acer Broker GPT"


@pytest.mark.asyncio
async def test_full_legacy_info_keeps_all_fields_when_binding_session(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "dot")
    full = {f"legacy_{i}": f"value_{i}" for i in range(MAX_CLIENT_INFO_KEYS)}
    first = await register_instance(principal="dot", client_info=full)

    await tools.office_hello(_ctx("dot"), first["instance"], "codex", "acer",
                             name="Acer Broker", session="Acer_Broker")

    row = await _row(sqlite_db, first["instance_id"])
    assert row.label == "Acer Broker"
    assert row.client_info == {**full, SESSION_KEY: "Acer_Broker"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "Acer Broker"])
async def test_reserved_session_refuses_hello_without_registry_writes(sqlite_db, monkeypatch, name):
    monkeypatch.setenv(tools.ENV, "dot")
    issued = await register_instance(principal="dot", label="Acer")

    with pytest.raises(ValueError, match="session label is reserved"):
        await tools.office_hello(_ctx("dot"), issued["instance"], "codex", "acer",
                                 name=name, session="dispatcher:test")

    async with sqlite_db() as db:
        assert (await db.execute(select(OfficeExecutorRow))).scalars().all() == []
        assert (await db.execute(select(OfficeExecutorEventRow))).scalars().all() == []
    row = await _row(sqlite_db, issued["instance_id"])
    assert (row.label, row.client_info) == ("Acer", {})


@pytest.mark.asyncio
async def test_bound_session_belongs_to_its_instance_within_shared_principal(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "dot")
    first = await register_instance(principal="dot", label="Acer Broker", session="Acer_Broker")
    second = await register_instance(principal="dot", label="Acer")

    with pytest.raises(ValueError, match="already bound"):
        await tools.office_hello(_ctx("dot"), second["instance"], "codex", "acer",
                                 name="Acer", session="acer_broker")
    with pytest.raises(ValueError, match="does not match"):
        await register_instance(principal="dot", resume=first["instance"], session="another")
    with pytest.raises(ValueError, match="already bound"):
        await register_instance(principal="dot", session="Acer_Broker")
    await register_instance(principal="claude", session="Acer_Broker")

    async with sqlite_db() as db:
        assert (await db.execute(select(OfficeExecutorRow))).scalars().all() == []
        assert (await db.execute(select(OfficeExecutorEventRow))).scalars().all() == []
    row = await _row(sqlite_db, first["instance_id"])
    assert (row.label, row.epoch, row.client_info) == (
        "Acer Broker", first["epoch"], {SESSION_KEY: "Acer_Broker"})
    row = await _row(sqlite_db, second["instance_id"])
    assert (row.label, row.client_info) == ("Acer", {})


@pytest.mark.asyncio
async def test_enrollment_rejection_rolls_back_label_and_session(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "dot")
    issued = await register_instance(principal="dot", label="Acer")
    args = (_ctx("dot"), issued["instance"], "codex", "acer")
    await tools.office_hello(*args, registration_version=2, account="dot")

    with pytest.raises(ValueError, match="registration downgrade"):
        await tools.office_hello(*args, name="Acer Broker", session="Acer_Broker")

    row = await _row(sqlite_db, issued["instance_id"])
    assert (row.label, row.client_info) == ("Acer", {})


@pytest.mark.asyncio
async def test_team_shows_the_latest_given_name_and_falls_back_to_the_session(sqlite_db):
    from vera_shared.room import messages

    first = await register_instance(principal="dot", label="Старое имя", session="acer_broker")
    await register_instance(principal="dot", label="Acer Broker", resume=first["instance"])
    await register_instance(principal="claude-duet", label="Duet")
    for agent, session in (("dot", "Acer_Broker"), ("dot", "PM_Astra_Acer"),
                           ("claude-duet", None)):
        await messages.post_message(room="main", message_id=f"{agent}-{session}",
                                    from_agent=agent, from_session=session, body="synthetic")
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
    names = {(p["agent"], p["session"]): p["name"] for p in data["executors"]}
    assert names["dot", "Acer_Broker"] == "Codex, Acer: Брокер"
    assert names["dot", "PM_Astra_Acer"] == "Codex, Acer: Ведение задач"
    assert names["claude-duet", None] == "Дуэт"


@pytest.mark.asyncio
async def test_a_renamed_chat_replaces_the_old_name_on_the_next_entry(sqlite_db):
    from vera_shared.room import messages

    first = await room_instance_tools.room_instance_hello(
        _ctx("dot"), label="PM Astra Acer", session="PM_Astra_Acer")
    await messages.post_message(room="main", message_id="pm", from_agent="dot",
                                from_session="PM_Astra_Acer", body="synthetic")
    await room_instance_tools.room_instance_hello(
        _ctx("dot"), label="Astra · менеджер", resume=first["instance"], session="PM_Astra_Acer")
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
    names = {(p["agent"], p["session"]): p["name"] for p in data["executors"]}
    assert names["dot", "PM_Astra_Acer"] == "Codex, Acer: Astra · менеджер"


@pytest.mark.asyncio
async def test_console_shows_program_and_place_but_keeps_the_stored_label(sqlite_db, monkeypatch):
    from vera_mcp.office_passport_types import Hardware, ModelClaim
    from vera_shared.room import messages

    monkeypatch.setenv(tools.ENV, "dot")
    issued = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1-sol", label="Asus · ревью Офиса", session="review")
    await tools.office_hello(
        _ctx("dot"), issued["instance"], "codex", "DESKTOP-1", account="dot",
        registration_version=3, model=ModelClaim(declared="gpt-6.1-sol"),
        hardware=Hardware(name="ASUS ZenBook DESKTOP-1"))
    await messages.post_message(room="main", message_id="review", from_agent="dot",
                                from_session="review", body="synthetic")
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
    row, = data["registrations"]
    person, = data["executors"]
    assert row["label"] == person["name"] == "Codex, Asus: Ревью Офиса"
    assert row["raw_label"] == "Asus · ревью Офиса"
    assert (await _row(sqlite_db, issued["instance_id"])).label == "Asus · ревью Офиса"


def test_rules_ask_every_executor_for_a_human_name():
    from vera_mcp import office_rules

    text = office_rules.snapshot()["text"]
    assert office_rules.VERSION >= 3
    assert "В label передай коротко по-русски, чем занят" in text
