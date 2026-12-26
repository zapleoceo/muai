"""A registered client returns to its own session with its recovery key, without the owner.

Principal and label prove nothing. A foreign session of the same account, a wrong or revoked key,
a foreign live lease, ambiguity or an owner's ban are refused and change nothing."""
from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace

import pytest
from dashboard.console import session_release
from dashboard.console.registrations import registration_reference
from sqlalchemy import select
from vera_mcp import room_enrollment, short_tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_mcp.tool_errors import refusal_text
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.room import tasks
from vera_shared.room.lease_check import StaleInstance, resolve_instance
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_keys import RECOVERY_KEY, SESSION_KEY
from vera_shared.room.lease_names import RegistrationConflict
from vera_shared.room.lease_recovery import RECOVERY_AUDIT, REVOKED_KEY
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

KEY = "k" * 40
OTHER = "o" * 40


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def _dot(**kw):
    return await register_instance(principal="dot", session="DOT", label="DOT", **kw)


async def _lose(first):
    """The reply with the newest handle is lost: only the first handle is left, and it is stale."""
    return await _dot(resume=first["instance"])


async def _rows(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(Instance)))


async def _audit(sqlite_db, kind=RECOVERY_AUDIT):
    async with sqlite_db() as db:
        return [row.body for row in await db.scalars(select(Item).where(Item.kind == kind))]


async def _claim(handle, task="work", **kw):
    return await tasks.claim(room="main", task_id=task, agent="dot", title="Работа", lease_seconds=600,
                             session="DOT", instance=handle, **kw)


async def test_lost_handle_is_recovered_by_the_key_without_the_owner(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    lost = await _lose(first)
    with pytest.raises(StaleInstance):
        await _dot(resume=first["instance"])
    with pytest.raises(RegistrationConflict):
        await _dot()  # Without the key the name stays protected.
    back = await _dot(recovery=KEY)
    assert back["instance_id"] == first["instance_id"] and back["epoch"] == lost["epoch"] + 1
    assert back["recovered"] and back["resumed"] and back["recovery_bound"]
    for handle in (first["instance"], lost["instance"]):
        with pytest.raises(StaleInstance):
            async with sqlite_db() as db:
                await resolve_instance(db, "dot", handle)
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", back["instance"])).epoch == back["epoch"]
    assert len(await _rows(sqlite_db)) == 1  # One record per client, no duplicate.
    (entry,) = await _audit(sqlite_db)
    assert (entry["by"], entry["session"], entry["epoch"], entry["new_epoch"]) == (
        "self", "DOT", lost["epoch"], back["epoch"])
    assert KEY not in str(entry) and _sha(KEY) not in str(entry)


async def test_repeated_recovery_of_the_same_client_keeps_one_record(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    again = [await _dot(recovery=KEY) for _ in range(3)]
    assert {item["instance_id"] for item in again} == {first["instance_id"]}
    assert [item["epoch"] for item in again] == [2, 3, 4]
    assert len(await _rows(sqlite_db)) == 1


@pytest.mark.parametrize("key", [OTHER, "short", KEY.upper()])
async def test_wrong_key_changes_nothing(sqlite_db, key):
    first = await _dot(recovery_sha256=_sha(KEY))
    with pytest.raises(RegistrationConflict):
        await _dot(recovery=key)
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", first["instance"])).epoch == 1
    assert not await _audit(sqlite_db)


async def test_session_without_a_bound_key_still_needs_the_owner(sqlite_db):
    first = await _dot()
    with pytest.raises(RegistrationConflict):
        await _dot(recovery=KEY)
    async with sqlite_db() as db:
        assert await resolve_instance(db, "dot", first["instance"])


async def test_two_competitors_under_the_shared_dot_account(sqlite_db):
    mine = await _dot(recovery_sha256=_sha(KEY))
    other = await register_instance(principal="dot", session="Duet", label="Duet", recovery_sha256=_sha(OTHER))
    # The competitor knows the principal and the label, but not the key of DOT.
    for attempt in ({"recovery": OTHER}, {}, {"recovery": OTHER, "label": "DOT"}):
        with pytest.raises(RegistrationConflict):
            await register_instance(principal="dot", session="DOT", **attempt)
    # Another account with the same label and even the same key gets nothing either.
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="codex", session="DOT", label="DOT", recovery=KEY)
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", mine["instance"])).epoch == 1
        assert (await resolve_instance(db, "dot", other["instance"])).epoch == 1
    back = await register_instance(principal="dot", session="Duet", label="Duet", recovery=OTHER)
    assert back["instance_id"] == other["instance_id"]


async def test_parallel_recoveries_leave_exactly_one_live_handle(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    results = await asyncio.gather(*(_dot(recovery=KEY) for _ in range(2)), return_exceptions=True)
    issued = [r for r in results if isinstance(r, dict)]
    assert issued
    assert len({r["epoch"] for r in issued}) == len(issued)
    live = []
    for handle in [first["instance"], *(r["instance"] for r in issued)]:
        try:
            async with sqlite_db() as db:
                live.append(await resolve_instance(db, "dot", handle))
        except StaleInstance:
            pass
    assert len(live) == 1 and live[0].epoch == max(r["epoch"] for r in issued)


async def test_own_lease_is_fenced_and_rebound_by_a_claim(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    held = await _claim(first["instance"])
    back = await _dot(recovery=KEY)
    with pytest.raises(StaleInstance):
        await _claim(first["instance"])  # The old process may not write any more.
    rebound = await _claim(back["instance"])
    assert rebound["fencing_token"] == held["fencing_token"] + 1
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        assert (row.holder_instance, row.holder_epoch) == (first["instance_id"], back["epoch"])


async def test_foreign_live_lease_under_the_session_refuses_recovery(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    await _claim(None)  # A legacy client holds a card under the session name DOT.
    with pytest.raises(RegistrationConflict, match="live lease"):
        await _dot(recovery=KEY)
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", first["instance"])).epoch == 1


async def test_disabled_executor_is_not_recovered(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    async with sqlite_db() as db:
        db.add(Reg(executor_id=first["instance_id"], principal="dot", epoch=1, runtime="Room MCP",
                   machine="cloud", status="disabled"))
    with pytest.raises(RegistrationConflict, match="disabled"):
        await _dot(recovery=KEY)


async def test_ambiguous_session_is_refused(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    second = await register_instance(principal="dot", session="Spare", recovery_sha256=_sha(KEY))
    async with sqlite_db() as db:  # Damaged data: two instances under one session label.
        row = await db.get(Instance, second["instance_id"])
        row.client_info = {**row.client_info, SESSION_KEY: "dot"}
        await db.commit()
    with pytest.raises(RegistrationConflict, match="ambiguous"):
        await _dot(recovery=KEY)
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", first["instance"])).epoch == 1


async def test_resume_keeps_the_key_and_can_rotate_it(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    resumed = await _dot(resume=first["instance"], client_info={"executor_model": "m-1", RECOVERY_KEY: "x"})
    async with sqlite_db() as db:
        assert (await db.get(Instance, first["instance_id"])).client_info[RECOVERY_KEY]["sha256"] == _sha(KEY)
    await _dot(resume=resumed["instance"], recovery_sha256=_sha(OTHER))
    with pytest.raises(RegistrationConflict):
        await _dot(recovery=KEY)  # The rotated-out key is dead.
    assert (await _dot(recovery=OTHER))["instance_id"] == first["instance_id"]


async def test_key_binding_of_an_existing_session_needs_its_live_handle(sqlite_db):
    first = await _dot()
    with pytest.raises(RegistrationConflict):
        await _dot(recovery_sha256=_sha(OTHER))  # A stranger cannot bind a key to a taken name.
    await _dot(resume=first["instance"], recovery_sha256=_sha(KEY))
    assert (await _dot(recovery=KEY))["instance_id"] == first["instance_id"]


async def test_owner_revokes_the_key(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    reference = registration_reference(first["instance_id"], first["epoch"])
    assert await session_release.revoke_recovery(reference) == {"revoked": True}
    assert await session_release.revoke_recovery(reference) == {"revoked": False}
    with pytest.raises(RegistrationConflict):
        await _dot(recovery=KEY)
    async with sqlite_db() as db:
        assert await resolve_instance(db, "dot", first["instance"])  # The live handle is untouched.
    (entry,) = await _audit(sqlite_db, session_release.REVOKE_AUDIT)
    assert (entry["by"], entry["session"]) == ("owner", "DOT")


async def test_freeing_the_name_revokes_the_key(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    await session_release.free_session(registration_reference(first["instance_id"], first["epoch"]))
    async with sqlite_db() as db:
        assert RECOVERY_KEY not in (await db.get(Instance, first["instance_id"])).client_info
    (entry,) = await _audit(sqlite_db, session_release.AUDIT)
    assert entry["recovery_revoked"] is True
    fresh = await _dot()  # The name is free again, the old key does not resurrect the old record.
    with pytest.raises(RegistrationConflict):
        await _dot(recovery=KEY)
    assert fresh["instance_id"] != first["instance_id"]


@pytest.mark.parametrize("release", [session_release.revoke_recovery, session_release.free_session])
async def test_withdrawn_key_is_never_bound_again(sqlite_db, release):
    """The listener sends the sha256 of its saved key at every registration, also after the withdrawal."""
    first = await _dot(recovery_sha256=_sha(KEY))
    await release(registration_reference(first["instance_id"], first["epoch"]))
    resume = {"resume": first["instance"]} if release is session_release.revoke_recovery else {}
    now = await _dot(**resume, recovery_sha256=_sha(KEY), issue_recovery=True)
    assert now["recovery_key"] != KEY and now["recovery_bound"]
    for attempt in ({}, {"recovery_sha256": _sha(OTHER)}):
        with pytest.raises(RegistrationConflict):
            await _dot(recovery=KEY, **attempt)
    async with sqlite_db() as db:
        assert (await resolve_instance(db, "dot", now["instance"])).epoch == now["epoch"]
    back = await _dot(recovery=now["recovery_key"], recovery_sha256=_sha(KEY))
    assert back["instance_id"] == now["instance_id"]
    again = await _dot(recovery=now["recovery_key"])  # The withdrawn digest did not replace the live key.
    assert again["epoch"] == back["epoch"] + 1
    # Neither another session nor a client that gets no key from the server can bring it back.
    spare = await register_instance(principal="dot", session="Spare", recovery_sha256=_sha(KEY))
    assert not spare["recovery_bound"]
    assert len(await _audit(sqlite_db, REVOKED_KEY)) == 1


@pytest.mark.parametrize("release", [session_release.revoke_recovery, session_release.free_session])
@pytest.mark.parametrize("stranger", ["codex", "claude", "broker"])
async def test_revocation_gives_nothing_to_another_principal(sqlite_db, release, stranger):
    first = await _dot(recovery_sha256=_sha(KEY))
    await _claim(first["instance"])
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).lease_until = utc_naive_now()
        await db.commit()
    await release(registration_reference(first["instance_id"], first["epoch"]))
    for proof in ({"recovery": KEY}, {"resume": first["instance"]}):
        with pytest.raises((RegistrationConflict, StaleInstance)):
            await register_instance(principal=stranger, session="DOT", label="DOT", **proof)
    own = await register_instance(principal=stranger, session="Own", recovery_sha256=_sha(KEY))
    assert own["instance_id"] != first["instance_id"] and not own["recovery_bound"]
    async with sqlite_db() as db:
        row = await db.get(Instance, first["instance_id"])
        card = await db.get(RoomTaskRow, ("main", "work"))
        assert row.principal == "dot" and card.holder_instance == first["instance_id"]
        with pytest.raises(StaleInstance):
            await resolve_instance(db, stranger, first["instance"])


async def test_owner_starts_a_session_that_lost_its_handle_before_the_keys(sqlite_db):
    """DOT today: no key, the handle is lost. The owner frees the name, then DOT enters and asks for a key."""
    old = await _dot()
    ask = {"model": "gpt-6.1", "label": "DOT", "session": "DOT", "issue_recovery": True}
    with pytest.raises(RegistrationConflict):
        await room_enrollment.room_executor_register(_ctx("dot"), **ask)
    await session_release.free_session(registration_reference(old["instance_id"], old["epoch"]))
    first = await room_enrollment.room_executor_register(_ctx("dot"), **ask)
    woken = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", session="DOT", recovery=first["recovery_key"])
    assert woken["instance_id"] == first["instance_id"] != old["instance_id"]


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def test_mcp_registration_recovers_and_ignores_the_key_with_resume(sqlite_db):
    first = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", label="DOT", session="DOT", recovery_sha256=_sha(KEY))
    back = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", label="DOT", session="DOT", recovery=KEY)
    assert back["instance_id"] == first["instance_id"] and back["recovered"]
    again = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", session="DOT", resume=back["instance"], recovery="z" * 40)
    assert again["epoch"] == back["epoch"] + 1 and not again["recovered"]


async def test_no_key_is_shown_to_a_client_that_did_not_ask(sqlite_db):
    first = await room_enrollment.room_executor_register(_ctx("dot"), model="gpt-6.1", label="DOT", session="DOT")
    short = await short_tools.hello(_ctx("dot"), model="gpt-6.1", session="DOT", resume=first["instance"])
    assert "recovery_key" not in first and not first["recovery_bound"] and "recovery_key" not in short


async def test_client_that_asks_gets_its_key_once_and_returns_with_it(sqlite_db, caplog):
    """The server makes the key for a client that cannot hash, and stores only the digest."""
    call = {"model": "gpt-6.1", "label": "DOT", "session": "DOT", "issue_recovery": True}
    first = await room_enrollment.room_executor_register(_ctx("dot"), **call)
    key = first["recovery_key"]
    resumed = await room_enrollment.room_executor_register(_ctx("dot"), **call, resume=first["instance"])
    assert "recovery_key" not in resumed and resumed["recovery_bound"]
    # A neighbour from the same OAuth client knows the account, the name and the public id.
    for attempt in ({}, {"recovery": first["instance_id"].ljust(40, "x")}, {"resume": first["instance"]}):
        with pytest.raises((RegistrationConflict, StaleInstance)):
            await room_enrollment.room_executor_register(_ctx("dot"), **call, **attempt)
    back = await room_enrollment.room_executor_register(_ctx("dot"), **call, recovery=key)
    assert back["instance_id"] == first["instance_id"] and "recovery_key" not in back
    async with sqlite_db() as db:
        row = await db.get(Instance, first["instance_id"])
        assert key not in str(row.client_info) and row.client_info[RECOVERY_KEY]["sha256"] == _sha(key)
    assert key not in str(await _audit(sqlite_db)) and key not in caplog.text


async def test_session_registered_before_the_keys_gets_one_with_its_live_handle(sqlite_db):
    old = await _dot()
    assert "recovery_key" not in old
    now = await room_enrollment.room_executor_register(
        _ctx("dot"), model="gpt-6.1", session="DOT", resume=old["instance"], issue_recovery=True)
    assert (await _dot(recovery=now["recovery_key"]))["instance_id"] == old["instance_id"]


async def test_short_hello_passes_the_key_to_the_client(sqlite_db):
    first = await short_tools.hello(_ctx("dot"), model="gpt-6.1", label="DOT", session="DOT",
                                    issue_recovery=True)
    back = await short_tools.hello(_ctx("dot"), model="gpt-6.1", session="DOT", recovery=first["recovery_key"])
    assert back["instance"] != first["instance"] and "recovery_key" not in back


def test_refusals_point_to_the_recovery_key_and_still_to_the_owner():
    for error in (StaleInstance("x"), RegistrationConflict("x")):
        text = refusal_text(error)
        assert "recovery" in text and "владельца" in text and "освободить имя сессии" in text


async def test_recovered_registration_loses_readiness_of_the_old_epoch(sqlite_db):
    first = await _dot(recovery_sha256=_sha(KEY))
    async with sqlite_db() as db:
        db.add(Reg(executor_id=first["instance_id"], principal="dot", epoch=1, runtime="Room MCP",
                   machine="cloud", status="ready", ready_until=utc_naive_now()))
    await _dot(recovery=KEY)
    async with sqlite_db() as db:
        reg = await db.get(Reg, first["instance_id"])
        assert reg.ready_until is None and reg.epoch == 1  # The registry sees a reconnect.
