"""The owner frees a session name after the handle was lost. Nobody else can."""
import asyncio

import pytest
from console_kit import client, console_app
from dashboard.console import session_release
from dashboard.console.pult_operations import OPERATIONS
from dashboard.console.registrations import registration_reference
from fastapi import HTTPException
from sqlalchemy import select
from vera_mcp.tool_errors import refusal_text
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_lease_refusal
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import tasks
from vera_shared.room.lease_check import StaleInstance, resolve_instance
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_names import RegistrationConflict
from vera_shared.timeutil import utc_naive_now

URL = "/console/api/registrations/free-session"


async def _dot(**kw):
    return await register_instance(principal="codex", session="DOT", label="DOT", **kw)


def _ref(joined):
    return registration_reference(joined["instance_id"], joined["epoch"])


async def _claim(joined, **kw):
    return await tasks.claim(room="main", task_id="work", agent="codex", title="Работа", lease_seconds=600,
                             session="DOT", instance=joined and joined["instance"], **kw)


async def _audit(sqlite_db):
    async with sqlite_db() as db:
        return [row.body for row in await db.scalars(select(Item).where(Item.kind == session_release.AUDIT))]


@pytest.mark.asyncio
async def test_lost_handle_is_replaced_after_the_owner_frees_the_name(sqlite_db):
    first = await _dot()
    lost = await _dot(resume=first["instance"])  # The reply with the new handle never arrived.
    async with sqlite_db() as db:
        db.add(Reg(executor_id=lost["instance_id"], principal="codex", epoch=lost["epoch"], runtime="Room MCP",
                   machine="cloud", status="ready", ready_until=utc_naive_now()))
    with pytest.raises(StaleInstance):
        await _dot(resume=first["instance"])
    with pytest.raises(RegistrationConflict):
        await _dot()
    async with client(console_app()) as http:
        answer = await http.post(URL, json={"reference": _ref(lost), "confirmed": True})
    assert answer.status_code == 200 and answer.json() == {"freed": True, "session": "DOT", "leases": 0}
    async with sqlite_db() as db:
        old, reg = await db.get(Instance, lost["instance_id"]), await db.get(Reg, lost["instance_id"])
        assert old.label is None and "session" not in old.client_info
        assert (reg.status, reg.ready_until, reg.epoch) == ("offline", None, old.epoch)
    for handle in (first["instance"], lost["instance"]):
        with pytest.raises(StaleInstance):
            await _dot(resume=handle)
        with pytest.raises(StaleInstance):
            async with sqlite_db() as db:
                await resolve_instance(db, "codex", handle)
    fresh = await _dot()
    assert fresh["instance_id"] != lost["instance_id"]
    (entry,) = await _audit(sqlite_db)
    assert (entry["by"], entry["instance_id"], entry["session"]) == ("owner", lost["instance_id"], "DOT")
    assert entry["at"]


@pytest.mark.asyncio
async def test_disabled_executor_stays_disabled(sqlite_db):
    joined = await _dot()
    async with sqlite_db() as db:
        db.add(Reg(executor_id=joined["instance_id"], principal="codex", epoch=1, runtime="Room MCP",
                   machine="cloud", status="disabled"))
    await session_release.free_session(_ref(joined))
    async with sqlite_db() as db:
        assert (await db.get(Reg, joined["instance_id"])).status == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_instance", [True, False])
async def test_live_lease_needs_a_separate_confirmation(sqlite_db, with_instance):
    joined = await _dot()
    held = await _claim(joined if with_instance else None)
    async with client(console_app()) as http:
        refused = await http.post(URL, json={"reference": _ref(joined), "confirmed": True})
        assert refused.status_code == 409 and "Аренда действует до" in refused.json()["detail"]
        async with sqlite_db() as db:
            await resolve_instance(db, "codex", joined["instance"])  # Nothing has changed.
        assert not await _audit(sqlite_db)
        done = await http.post(URL, json={"reference": _ref(joined), "confirmed": True, "live_lease_confirmed": True})
    assert done.json() == {"freed": True, "session": "DOT", "leases": 1}
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        assert (row.lease_holder, row.fencing_token) == ("codex", held["fencing_token"])
    (entry,) = await _audit(sqlite_db)
    assert entry["live_lease_confirmed"] and entry["leases"][0]["task_id"] == "work"
    assert (await _claim(await _dot(), takeover=True))["lease_holder"] == "codex"


@pytest.mark.asyncio
async def test_two_parallel_calls_free_the_name_once(sqlite_db):
    joined = await _dot()
    results = await asyncio.gather(*(session_release.free_session(_ref(joined)) for _ in range(2)),
                                   return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert len(await _audit(sqlite_db)) == 1
    with pytest.raises(HTTPException) as again:
        await session_release.free_session(_ref(joined))
    assert again.value.status_code == 409


@pytest.mark.asyncio
async def test_a_session_that_came_back_is_not_touched(sqlite_db):
    joined = await _dot()
    back = await _dot(resume=joined["instance"])
    with pytest.raises(HTTPException):
        await session_release.free_session(_ref(joined))
    async with sqlite_db() as db:
        assert await resolve_instance(db, "codex", back["instance"])


@pytest.mark.asyncio
async def test_only_the_owner_on_a_console_page_can_free_a_name(sqlite_db):
    joined = await _dot()
    body = {"reference": _ref(joined), "confirmed": True}
    async with client(console_app(), signed_in=False) as http:
        assert (await http.post(URL, json=body)).status_code == 401
    async with client(console_app()) as http:
        assert (await http.post(URL, json=body, headers={"origin": "https://evil.test"})).status_code == 403
        assert (await http.post(URL, json={**body, "confirmed": False})).status_code == 400
        marker = VIA_MCP.set(True)
        try:
            assert (await http.post(URL, json=body)).status_code == 403
        finally:
            VIA_MCP.reset(marker)
    async with sqlite_db() as db:
        assert await resolve_instance(db, "codex", joined["instance"])
    assert not await _audit(sqlite_db)


def test_no_mcp_tool_or_pult_operation_frees_a_name():
    from vera_mcp import room_enrollment, room_instance_tools

    assert not any("free-session" in name for name in OPERATIONS)
    for module in (room_enrollment, room_instance_tools):
        assert not hasattr(module, "free_session")


@pytest.mark.asyncio
async def test_registration_revokes_the_old_handle_without_a_personal_lease_filter(sqlite_db):
    old = await _dot()
    await session_release.free_session(_ref(old))
    fresh = await _dot()
    await tasks.open_task(room="main", task_id="private", title="Личное", paths=None, project="personal",
                          agent="office_dashboard", auto_pickup=True)
    async with sqlite_db() as db:
        row, now = await db.get(RoomTaskRow, ("main", "private")), utc_naive_now()
        ident = await resolve_instance(db, "codex", fresh["instance"])
        assert await pm_lease_refusal.refusal(db, row, now, "codex", "DOT", ident) is None
        with pytest.raises(StaleInstance):
            await resolve_instance(db, "codex", old["instance"])
    other = await register_instance(principal="codex", session="Dev", label="Dev")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "private"))
        ident = await resolve_instance(db, "codex", other["instance"])
        assert await pm_lease_refusal.refusal(db, row, utc_naive_now(), "codex", "DOT", ident) is None


def test_refusals_tell_a_locked_out_session_to_ask_the_owner():
    for error in (StaleInstance("x"), RegistrationConflict("x")):
        text = refusal_text(error)
        assert "владельца" in text and "освободить имя сессии" in text
