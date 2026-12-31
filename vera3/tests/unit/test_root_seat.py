"""The keeper of a session with rights returns through its dedicated hub login, without a handle or a key.

The name a caller writes proves nothing: a developer under the same account, the same agent name behind
another token and a damaged setting get the ordinary refusal. The owner's ban stays."""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from vera_mcp import room_enrollment
from vera_mcp.auth import CLIENT_SCOPE_KEY, BearerAuthMiddleware
from vera_mcp.hub_delegate import HUB_AGENT_HEADER
from vera_mcp.room_caller import collect_caller
from vera_mcp.root_seat import (
    ROOT_SEAT_SCOPE_KEY,
    RootSeat,
    attested_session_of,
    root_seat,
    seat_of,
)
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.room.lease_check import StaleInstance, resolve_instance
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_keys import RECOVERY_KEY
from vera_shared.room.lease_names import RegistrationConflict
from vera_shared.room.lease_recovery import RECOVERY_AUDIT

SEAT = "dot-keeper:dot:DOT"
HUB_TOKEN = "h" * 64
DEV_TOKEN = "d" * 64
KEEPER_TOKEN = "k" * 64


def _ctx(principal: str, kept: str | None = None) -> SimpleNamespace:
    scope = {CLIENT_SCOPE_KEY: principal, **({ROOT_SEAT_SCOPE_KEY: kept} if kept else {})}
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope=scope)))


async def _join(ctx: SimpleNamespace, **fields) -> dict:
    return await room_enrollment.room_executor_register(ctx, model="unknown", **fields)


async def _audit(sqlite_db) -> list[dict]:
    async with sqlite_db() as db:
        return [row.body for row in await db.scalars(select(Item).where(Item.kind == RECOVERY_AUDIT))]


def test_the_setting_names_the_agent_the_account_and_the_session(monkeypatch):
    monkeypatch.delenv("ROOM_ROOT_SEAT", raising=False)
    assert root_seat() is None and seat_of("hub", "dot-keeper") is None
    monkeypatch.setenv("ROOM_ROOT_SEAT", " dot-keeper : dot : DOT ")
    assert root_seat() == RootSeat("dot-keeper", "dot", "DOT")
    assert seat_of("hub", "dot-keeper") == RootSeat("dot-keeper", "dot", "DOT")
    assert seat_of("hub", "dot") is None, "the shared account of developers is not the keeper"
    assert seat_of("dot-keeper", "dot-keeper") is None, "only a call the hub delegated counts"


@pytest.mark.parametrize("raw", ["dot-keeper", "dot-keeper:dot", "dot-keeper:dot:", "dot:dot:DOT", "Keeper:dot:DOT",
                                 ":dot:DOT", "dot-keeper::DOT", "dot-keeper:dot:" + "s" * 129])
def test_a_damaged_setting_closes_the_entry(monkeypatch, raw):
    monkeypatch.setenv("ROOM_ROOT_SEAT", raw)
    assert root_seat() is None and seat_of("hub", "dot-keeper") is None


def test_only_the_middleware_value_counts():
    assert attested_session_of(_ctx("dot", "DOT")) == "DOT"
    assert attested_session_of(_ctx("dot")) is None
    assert attested_session_of(SimpleNamespace(request_context=SimpleNamespace(request=None))) is None


async def _through(token: str, agent: str | None) -> dict:
    seen: dict = {}

    async def app(scope, receive, send):
        seen.update(scope)

    headers = [(b"authorization", f"Bearer {token}".encode())]
    if agent:
        headers.append((HUB_AGENT_HEADER, agent.encode()))
    await BearerAuthMiddleware(app)({"type": "http", "path": "/mcp", "headers": headers}, None, None)
    return seen


@pytest.mark.asyncio
async def test_the_hub_login_of_the_keeper_becomes_the_account_with_its_session(monkeypatch):
    monkeypatch.setenv("ROOM_TOKENS", f"hub:{HUB_TOKEN},codex:{DEV_TOKEN},dot-keeper:{KEEPER_TOKEN}")
    monkeypatch.delenv("MCP_TOKENS", raising=False)
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.setenv("HUB_DELEGATE_CLIENTS", "hub")
    monkeypatch.setenv("ROOM_ROOT_SEAT", SEAT)
    keeper = await _through(HUB_TOKEN, "dot-keeper")
    assert (keeper[CLIENT_SCOPE_KEY], keeper[ROOT_SEAT_SCOPE_KEY]) == ("dot", "DOT")
    for token, agent, name in ((HUB_TOKEN, "dot", "dot"), (HUB_TOKEN, "codex", "codex"), (HUB_TOKEN, None, "hub"),
                               (DEV_TOKEN, "dot-keeper", "codex"), (KEEPER_TOKEN, None, "dot-keeper")):
        seen = await _through(token, agent)
        assert seen[CLIENT_SCOPE_KEY] == name and ROOT_SEAT_SCOPE_KEY not in seen, (agent, name)
    monkeypatch.setenv("ROOM_ROOT_SEAT", "")
    off = await _through(HUB_TOKEN, "dot-keeper")
    assert off[CLIENT_SCOPE_KEY] == "dot-keeper" and ROOT_SEAT_SCOPE_KEY not in off


@pytest.mark.asyncio
async def test_a_new_runtime_returns_to_the_session_without_a_handle_or_a_key(sqlite_db):
    first = await register_instance(principal="dot", session="DOT", label="DOT")
    with pytest.raises(RegistrationConflict):
        await _join(_ctx("dot"), session="DOT")  # A developer under the same account knows the name only.
    back = await _join(_ctx("dot", "DOT"))  # The keeper does not even write the name.
    assert (back["instance_id"], back["epoch"]) == (first["instance_id"], 2)
    assert back["recovered"] and back["resumed"] and not back["recovery_bound"]
    with pytest.raises(StaleInstance):
        async with sqlite_db() as db:
            await resolve_instance(db, "dot", first["instance"])
    again = await _join(_ctx("dot", "DOT"), session="dot")  # The case of the name does not matter.
    assert (again["instance_id"], again["epoch"]) == (first["instance_id"], 3)
    async with sqlite_db() as db:
        rows = list(await db.scalars(select(Instance)))
    assert len(rows) == 1 and RECOVERY_KEY not in rows[0].client_info
    entries = await _audit(sqlite_db)
    assert [(e["by"], e["session"], e["new_epoch"]) for e in entries] == [("hub", "DOT", 2), ("hub", "DOT", 3)]
    assert (await collect_caller("dot", again["instance"])).personal


@pytest.mark.asyncio
async def test_a_free_name_is_bound_by_the_keeper_and_stays_closed_to_the_developer(sqlite_db):
    mine = await _join(_ctx("dot", "DOT"), label="DOT")
    assert not mine["recovered"] and (await collect_caller("dot", mine["instance"])).personal
    with pytest.raises(RegistrationConflict):
        await _join(_ctx("dot"), session="DOT")
    dev = await _join(_ctx("dot"), session="dev-1")
    assert not (await collect_caller("dot", dev["instance"])).personal
    assert not await _audit(sqlite_db)


@pytest.mark.asyncio
async def test_another_session_through_the_same_login_is_an_ordinary_one(sqlite_db):
    first = await register_instance(principal="dot", session="DOT", label="DOT")
    other = await _join(_ctx("dot", "DOT"), session="side-work")
    assert other["instance_id"] != first["instance_id"] and not other["recovered"]
    assert not (await collect_caller("dot", other["instance"])).personal
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", first["instance"])).epoch == 1


@pytest.mark.asyncio
async def test_the_handle_and_the_key_keep_their_own_rules(sqlite_db):
    first = await _join(_ctx("dot", "DOT"))
    resumed = await _join(_ctx("dot", "DOT"), resume=first["instance"])
    assert (resumed["instance_id"], resumed["epoch"], resumed["recovered"]) == (first["instance_id"], 2, False)
    with pytest.raises(StaleInstance):
        await _join(_ctx("dot", "DOT"), resume=first["instance"])
    with pytest.raises(RegistrationConflict):
        await _join(_ctx("dot", "DOT"), recovery="w" * 40)  # A wrong key is still a wrong key.
    assert not await _audit(sqlite_db)


@pytest.mark.asyncio
async def test_the_owner_ban_stays(sqlite_db):
    first = await register_instance(principal="dot", session="DOT", label="DOT")
    async with sqlite_db() as db:
        db.add(Reg(executor_id=first["instance_id"], principal="dot", epoch=1, runtime="Room MCP",
                   machine="cloud", status="disabled"))
    with pytest.raises(RegistrationConflict, match="disabled"):
        await _join(_ctx("dot", "DOT"))
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", first["instance"])).epoch == 1
    assert not await _audit(sqlite_db)


def test_the_proof_is_never_a_parameter_of_the_tool():
    assert "attested" not in inspect.signature(room_enrollment.room_executor_register).parameters
