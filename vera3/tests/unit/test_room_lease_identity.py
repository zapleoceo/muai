"""Аренда по экземплярам через MCP-инструменты комнаты (SQLite; гонки — в integration/*_pg)."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from vera_mcp import room_handoff_tools as handoff_tools
from vera_mcp import room_instance_tools as inst_tools
from vera_mcp import room_question_tools as q_tools
from vera_mcp import room_tools as r
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.lease_instances import StaleInstance
from vera_shared.room.task_lease import apply_claim, claim_event, instance_required
from vera_shared.room.tasks import StaleLease, TaskBusy
from vera_shared.timeutil import utc_naive_now


def ctx(client: str):
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": client})))


CLAUDE, CODEX = ctx("claude"), ctx("codex")


@pytest.fixture(autouse=True)
def _rooms(monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.delenv("ROOM_LEASE_INSTANCE_REQUIRED", raising=False)


async def hello(c=CLAUDE, **kw) -> dict:
    return await inst_tools.room_instance_hello(c, **kw)


@pytest.mark.asyncio
async def test_hello_issues_handle_and_resume_bumps_epoch(sqlite_db):
    first = await hello(label="acer")
    assert first["ok"] and first["epoch"] == 1 and first["label"] == "acer"
    again = await hello(resume=first["instance"], label="acer-2")
    assert (again["instance_id"], again["epoch"], again["resumed"]) == (
        first["instance_id"], 2, True)
    with pytest.raises(StaleInstance):
        await hello(resume=first["instance"])
    with pytest.raises(StaleInstance):
        await hello(CODEX, resume=again["instance"])
    with pytest.raises(StaleInstance, match="malformed"):
        await hello(resume="no-separator")


@pytest.mark.asyncio
async def test_every_fenced_tool_checks_the_instance(sqlite_db):
    mine, other = await hello(), await hello()
    held = (await r.room_task_claim("T", CLAUDE, instance=mine["instance"]))["task"]
    tok = held["fencing_token"]
    assert held["holder_instance"] == mine["instance_id"] and held["holder_epoch"] == 1
    calls = (
        lambda i: r.room_task_update("T", tok, CLAUDE, note="n", instance=i),
        lambda i: r.room_task_progress("T", tok, CLAUDE, result="r", instance=i),
        lambda i: r.room_task_state("T", tok, CLAUDE, state="review", reason="x", instance=i),
        lambda i: r.room_task_wait("T", tok, CLAUDE, until_seconds=600, reason="w",
                                   instance=i),
        lambda i: q_tools.room_task_ask("T", tok, CLAUDE, question="q?", instance=i),
        lambda i: handoff_tools.room_task_handoff("T", tok, "codex", CLAUDE, instance=i),
    )
    for call in calls:
        for wrong in (other["instance"], None):
            with pytest.raises(StaleLease):
                await call(wrong)
    await r.room_task_update("T", tok, CLAUDE, note="ok", instance=mine["instance"])
    with pytest.raises(StaleLease):
        await r.room_task_release("T", tok, CLAUDE, instance=other["instance"])


@pytest.mark.asyncio
async def test_handoff_accept_binds_the_receivers_instance(sqlite_db):
    giver, taker = await hello(), await hello(CODEX)
    tok = (await r.room_task_claim("T", CLAUDE, instance=giver["instance"]))["task"][
        "fencing_token"]
    await handoff_tools.room_task_handoff("T", tok, "codex", CLAUDE, instance=giver["instance"])
    with pytest.raises(StaleLease):
        await handoff_tools.room_task_handoff_decline(
            "T", CLAUDE, fencing_token=tok, cancel=True, instance=None)
    got = (await handoff_tools.room_task_handoff_accept(
        "T", CODEX, instance=taker["instance"]))["task"]
    assert got["holder_instance"] == taker["instance_id"]
    await r.room_task_release("T", got["fencing_token"], CODEX, instance=taker["instance"])


@pytest.mark.asyncio
async def test_takeover_and_canary_through_tools(sqlite_db, monkeypatch):
    a, b = await hello(), await hello()
    tok = (await r.room_task_claim("T", CLAUDE, instance=a["instance"]))["task"]["fencing_token"]
    with pytest.raises(TaskBusy, match="another instance"):
        await r.room_task_claim("T", CLAUDE, instance=b["instance"])
    taken = (await r.room_task_claim("T", CLAUDE, instance=b["instance"],
                                     takeover=True))["task"]
    assert taken["fencing_token"] == tok + 1
    monkeypatch.setenv("ROOM_LEASE_INSTANCE_REQUIRED", " claude , dot")
    with pytest.raises(TaskBusy, match="room_instance_hello"):
        await r.room_task_claim("U", CLAUDE)
    with pytest.raises(TaskBusy, match="room_instance_hello"):
        await r.room_task_next(CLAUDE)
    assert (await r.room_task_claim("U", CODEX))["task"]["holder_instance"] is None


def test_instance_required_parses_the_canary_list(monkeypatch):
    monkeypatch.setenv("ROOM_LEASE_INSTANCE_REQUIRED", "claude, ,codex")
    assert instance_required("codex") and not instance_required("dot")


def test_claim_event_names():
    assert [claim_event(o) for o in ("claimed", "heartbeat", "rebind", "takeover")] == [
        "claimed", "heartbeat", "rebind", "rebind"]


def test_rebind_keeps_status_and_waits():
    now = utc_naive_now()
    row = RoomTaskRow(room="main", task_id="T", status="blocked", lease_holder="claude",
                      lease_until=now + timedelta(minutes=5), fencing_token=3,
                      holder_instance="li_x", holder_epoch=1, waiting_reason="ci",
                      waiting_until=now + timedelta(hours=1))
    from vera_shared.room.lease_instances import LeaseIdentity
    out = apply_claim(row, agent="claude", now=now, lease_seconds=60, session=None,
                      account=None, identity=LeaseIdentity("li_x", 2))
    assert (out, row.fencing_token, row.holder_epoch) == ("rebind", 4, 2)
    assert (row.status, row.waiting_reason) == ("blocked", "ci")
