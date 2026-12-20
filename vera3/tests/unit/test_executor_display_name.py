"""Имя исполнителя от владельца: передаётся при каждом входе в Офис и показывается в пульте."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from sqlalchemy import select
from vera_mcp import office_executor_tools as tools
from vera_mcp import room_enrollment, room_instance_tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room.lease_instances import SESSION_KEY


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _row(sqlite_db, instance_id: str) -> RoomLeaseInstanceRow:
    async with sqlite_db() as db:
        q = select(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.instance_id == instance_id)
        return (await db.execute(q)).scalar_one()


@pytest.mark.asyncio
async def test_every_entry_point_keeps_the_owner_given_name_and_session(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "dot")
    first = await room_instance_tools.room_instance_hello(
        _ctx("dot"), label="Acer Broker", session="Acer_Broker")
    row = await _row(sqlite_db, first["instance_id"])
    assert (row.label, row.client_info[SESSION_KEY]) == ("Acer Broker", "Acer_Broker")

    again = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", resume=first["instance"], session="Acer_Broker")
    row = await _row(sqlite_db, first["instance_id"])
    assert row.label == "Acer Broker"
    assert row.client_info == {"executor_model": "gpt-6.1", SESSION_KEY: "Acer_Broker"}

    resumed = await room_instance_tools.room_instance_hello(
        _ctx("dot"), resume=again["instance"], session="Acer_Broker_2")
    row = await _row(sqlite_db, first["instance_id"])
    assert row.client_info == {"executor_model": "gpt-6.1", SESSION_KEY: "Acer_Broker_2"}

    await tools.office_hello(_ctx("dot"), resumed["instance"], "codex", "acer",
                             name="Acer Broker GPT", session="Acer_Broker")
    row = await _row(sqlite_db, first["instance_id"])
    assert (row.label, row.client_info[SESSION_KEY]) == ("Acer Broker GPT", "Acer_Broker")
    await tools.office_hello(_ctx("dot"), resumed["instance"], "codex", "acer")
    assert (await _row(sqlite_db, first["instance_id"])).label == "Acer Broker GPT"


@pytest.mark.asyncio
async def test_team_shows_the_latest_given_name_and_falls_back_to_the_session(sqlite_db):
    from vera_shared.room import messages
    from vera_shared.room.lease_instances import register_instance

    await register_instance(principal="dot", label="Старое имя", session="acer_broker")
    await register_instance(principal="dot", label="Acer Broker", session="Acer_Broker")
    await register_instance(principal="claude-duet", label="Duet")
    for agent, session in (("dot", "Acer_Broker"), ("dot", "PM_Astra_Acer"),
                           ("claude-duet", None)):
        await messages.post_message(room="main", message_id=f"{agent}-{session}",
                                    from_agent=agent, from_session=session, body="synthetic")
    async with client(console_app()) as c:
        data = (await c.get("/console/api/overview")).json()
    names = {(p["agent"], p["session"]): p["name"] for p in data["executors"]}
    assert names["dot", "Acer_Broker"] == "Acer Broker"
    assert names["dot", "PM_Astra_Acer"] is None
    assert names["claude-duet", None] == "Duet"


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
    assert names["dot", "PM_Astra_Acer"] == "Astra · менеджер"


def test_rules_ask_every_executor_to_check_its_chat_name_on_entry():
    from vera_mcp import office_rules

    text = office_rules.snapshot()["text"]
    assert office_rules.VERSION >= 3
    assert "актуальным названием своего чата" in text
    assert "имя, которое Дмитрий указал в твоей инструкции" in text
