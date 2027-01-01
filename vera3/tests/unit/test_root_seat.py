"""The keeper of a session with rights returns through its dedicated hub login, without a handle or a key.

The name a caller writes proves nothing: a developer under the same account, the same agent name behind
another token and a damaged setting get the ordinary refusal. The owner's ban stays."""
from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from vera_mcp import pult_tools, room_enrollment
from vera_mcp.auth import (
    CLIENT_SCOPE_KEY,
    REALM_SCOPE_KEY,
    VERA_REALM,
    BearerAuthMiddleware,
)
from vera_mcp.hub_delegate import HUB_AGENT_HEADER
from vera_mcp.room_caller import collect_caller
from vera_mcp.root_seat import (
    ROOT_SEAT_SCOPE_KEY,
    RootSeat,
    attested_session_of,
    root_seats,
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
BOTH = SEAT + ", duet-keeper:claude-duet:Duet"
HUB_TOKEN = "h" * 64
DEV_TOKEN = "d" * 64
KEEPER_TOKEN = "k" * 64
COMPOSE = Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml"


def _deployed(service: str, name: str) -> str:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    raw = str(services[service]["environment"][name])
    prefix = "${" + name + "-"
    assert raw.startswith(prefix) and raw.endswith("}")
    return raw[len(prefix):-1]


def test_the_release_prepares_duet_oauth_without_activating_the_keepers(monkeypatch):
    assert _deployed("mcp", "ROOM_OAUTH_REDIRECT_HOSTS") == "chatgpt.com,claude.ai"
    assert _deployed("mcp", "ROOM_ROOT_SEAT") == ""
    actors = "claude-duet,dot,claude-cloud,codex-cloud"
    assert _deployed("mcp", "HUB_OAUTH_ACTORS") == actors
    assert _deployed("mcp-hub", "HUB_OAUTH_ACTORS") == actors
    monkeypatch.setenv("ROOM_ROOT_SEAT", BOTH)
    assert root_seats() == (
        RootSeat("dot-keeper", "dot", "DOT"),
        RootSeat("duet-keeper", "claude-duet", "Duet"),
    )
    monkeypatch.setenv("ROOM_ROOT_SEAT", _deployed("mcp", "ROOM_ROOT_SEAT"))
    assert root_seats() == (), "the inventory and owner consent precede activation"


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
    assert root_seats() == () and seat_of("hub", "dot-keeper") is None
    monkeypatch.setenv("ROOM_ROOT_SEAT", " dot-keeper : dot : DOT ")
    assert root_seats() == (RootSeat("dot-keeper", "dot", "DOT"),)
    assert seat_of("hub", "dot-keeper") == RootSeat("dot-keeper", "dot", "DOT")
    assert seat_of("hub", "dot") is None, "the shared account of developers is not the keeper"
    assert seat_of("dot-keeper", "dot-keeper") is None, "only a call the hub delegated counts"


def test_two_keepers_are_independent(monkeypatch):
    monkeypatch.setenv("ROOM_ROOT_SEAT", BOTH)
    assert seat_of("hub", "dot-keeper") == RootSeat("dot-keeper", "dot", "DOT")
    assert seat_of("hub", "duet-keeper") == RootSeat("duet-keeper", "claude-duet", "Duet")
    assert seat_of("hub", "claude-duet") is None and seat_of("hub", "codex") is None


@pytest.mark.parametrize("raw", [
    "dot-keeper", "dot-keeper:dot", "dot-keeper:dot:", "dot:dot:DOT", "Keeper:dot:DOT", ":dot:DOT", "dot-keeper::DOT",
    "dot-keeper:dot:" + "s" * 129,
    SEAT + ",",  # an empty entry
    SEAT + ",duet-keeper:claude-duet",  # one damaged entry closes the other too
    SEAT + ",dot-keeper:claude-duet:Duet",  # one agent would keep two sessions
    SEAT + ",other-keeper:dot:dot",  # one session would have two keepers
    SEAT + ",dot:claude-duet:Duet",  # the shared account of developers would become a keeper
    ",".join(f"keeper-{n}:dot:S{n}" for n in range(5)),  # more entries than the limit
])
def test_a_damaged_setting_closes_every_entry(monkeypatch, raw):
    monkeypatch.setenv("ROOM_ROOT_SEAT", raw)
    assert root_seats() == () and seat_of("hub", "dot-keeper") is None


def test_only_the_middleware_value_counts():
    assert attested_session_of(_ctx("dot", "DOT")) == "DOT"
    assert attested_session_of(_ctx("dot")) is None
    assert attested_session_of(SimpleNamespace(request_context=SimpleNamespace(request=None))) is None


async def _through(token: str, agent: str | None, path: str = "/mcp", family: str = "") -> dict:
    seen: dict = {}

    async def app(scope, receive, send):
        seen.update(scope)

    headers = [(b"authorization", f"Bearer {token}".encode())]
    if family:
        headers.append((b"x-vera-studio-family", family.encode()))
    if agent:
        headers.append((HUB_AGENT_HEADER, agent.encode()))
    await BearerAuthMiddleware(app)({"type": "http", "path": path, "headers": headers}, None, None)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "session"), [("dot", "DOT"), ("claude-duet", "Duet")])
async def test_only_the_approved_hub_grant_returns_its_seat(monkeypatch, actor, session):
    family = "a" * 32
    monkeypatch.setenv("ROOM_TOKENS", f"hub:{HUB_TOKEN},{actor}:{DEV_TOKEN}")
    monkeypatch.setenv("HUB_DELEGATE_CLIENTS", "hub")
    monkeypatch.setenv("ROOM_ROOT_SEAT", f"{actor}:{actor}:{session}@{family}")
    seated = await _through(HUB_TOKEN, actor, family=family)
    assert (seated[CLIENT_SCOPE_KEY], seated[ROOT_SEAT_SCOPE_KEY]) == (actor, session)
    for token, sent in ((DEV_TOKEN, family), (HUB_TOKEN, ""), (HUB_TOKEN, "b" * 32)):
        ordinary = await _through(token, actor, family=sent)
        assert ordinary[CLIENT_SCOPE_KEY] == actor and ROOT_SEAT_SCOPE_KEY not in ordinary


@pytest.mark.asyncio
async def test_shared_dot_cannot_call_the_pult_of_a_pinned_connector(monkeypatch):
    monkeypatch.setenv("ROOM_ROOT_SEAT", "dot:dot:DOT@" + "a" * 32)
    ctx = _ctx("dot")
    ctx.request_context.request.scope[REALM_SCOPE_KEY] = VERA_REALM
    monkeypatch.setattr(pult_tools, "encode_call", lambda *_: pytest.fail("unseated call signed"))
    with pytest.raises(ToolError, match="Нет доступа"):
        await pult_tools.pult_catalog(ctx)
    with pytest.raises(ToolError, match="Нет доступа"):
        await pult_tools.pult_call(ctx, "GET studio/settings", instance="caller supplied")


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
@pytest.mark.parametrize("path", ["/mcp", "/mcp/memory"])
async def test_each_keeper_is_its_account_in_the_memory_and_the_pult_too(monkeypatch, path):
    monkeypatch.setenv("MCP_TOKENS", f"hub:{HUB_TOKEN},codex:{DEV_TOKEN}")
    monkeypatch.delenv("ROOM_TOKENS", raising=False)
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.setenv("HUB_DELEGATE_CLIENTS", "hub")
    monkeypatch.setenv("ROOM_ROOT_SEAT", BOTH)
    for agent, name, kept in (("dot-keeper", "dot", "DOT"), ("duet-keeper", "claude-duet", "Duet")):
        seen = await _through(HUB_TOKEN, agent, path)
        assert (seen[CLIENT_SCOPE_KEY], seen[ROOT_SEAT_SCOPE_KEY], seen[REALM_SCOPE_KEY]) == (name, kept, VERA_REALM)
    for token, agent, name in ((HUB_TOKEN, "dot", "dot"), (HUB_TOKEN, None, "hub"), (DEV_TOKEN, "dot-keeper", "codex")):
        seen = await _through(token, agent, path)
        assert seen[CLIENT_SCOPE_KEY] == name and ROOT_SEAT_SCOPE_KEY not in seen, (agent, name)


@pytest.mark.asyncio
async def test_the_keeper_names_its_session_to_the_pult_without_a_handle(monkeypatch):
    seen = []

    def refuse(actor, payload, seat=None):
        seen.append((actor, seat))
        raise PermissionError

    monkeypatch.setattr(pult_tools, "encode_call", refuse)
    for ctx in (_ctx("dot", "DOT"), _ctx("dot")):
        ctx.request_context.request.scope[REALM_SCOPE_KEY] = VERA_REALM
        with pytest.raises(ToolError):
            await pult_tools.pult_catalog(ctx)
    assert seen == [("dot", {"session": "DOT"}), ("dot", None)]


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
