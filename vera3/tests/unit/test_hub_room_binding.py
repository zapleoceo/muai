from dataclasses import replace

import pytest
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.hub.room_binding import ConfirmedBinding, current_client


def test_only_current_confirmed_room_binding_resolves():
    session = RoomLeaseInstanceRow(
        instance_id="a", epoch=2, client_info={"hub_client_id": 7}
    )
    agent = HubAgentRow(id=7, enabled=True, access_generation=3)
    proof = ConfirmedBinding("a", 2, 7, 3)

    def resolve(binding=proof, owner=True, online=True):
        return current_client(session, agent, binding, same_owner=owner, online=online)

    assert resolve() == 7
    assert resolve(None) is None
    assert resolve(owner=False) is None
    assert resolve(online=False) is None
    for change in (
        {"instance_id": "b"},
        {"epoch": 1},
        {"agent_id": 8},
        {"access_generation": 2},
    ):
        assert resolve(replace(proof, **change)) is None
    agent.enabled = False
    assert resolve() is None


def test_conflicts_cannot_be_overwritten_by_a_later_row():
    from vera_shared.hub.room_binding import unique_bindings

    a = ConfirmedBinding("same-prefix-a", 2, 7, 3)
    b = replace(a, instance_id="same-prefix-b")
    old = replace(a, epoch=1)
    other = replace(a, agent_id=8)
    assert unique_bindings([a, a]) == {(a.instance_id, 2): a}
    for rows in ([a, other, a], [other, a, other]):
        assert unique_bindings([*rows, old, b]) == {
            (old.instance_id, 1): old,
            (b.instance_id, 2): b,
        }


@pytest.mark.asyncio
async def test_room_challenge_consumed_once_and_invalidated_on_reconnect(sqlite_db):
    from vera_shared.hub.room_challenge import consume, issue

    session = RoomLeaseInstanceRow(instance_id="a", epoch=2)
    async with sqlite_db() as db:
        token = await issue(db, session)
        assert await consume(db, token, session)
        assert not await consume(db, token, session)
        token = await issue(db, session)
        session.epoch += 1
        assert not await consume(db, token, session)
        session.epoch -= 1
        assert not await consume(db, token, session)



@pytest.mark.asyncio
async def test_expiry_and_cleanup_preserve_other_documents(sqlite_db, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    from vera_shared.hub import room_challenge as challenge

    start = datetime.now(UTC)

    class Clock:
        at = start

        @classmethod
        def now(cls, tz):
            return cls.at

    monkeypatch.setattr(challenge, "datetime", Clock)
    session = RoomLeaseInstanceRow(instance_id="example", epoch=1)
    async with sqlite_db() as db:
        db.add(Item(kind="other", id="keep", body={"expires": 0}))
        expired = await challenge.issue(db, session)
        unused = await challenge.issue(db, RoomLeaseInstanceRow(instance_id="b", epoch=1))
        Clock.at += timedelta(seconds=60)
        assert not await challenge.consume(db, expired, session)
        fresh = await challenge.issue(db, session)
        assert await db.get(Item, (challenge.KIND, challenge._key(unused))) is None
        assert await db.get(Item, ("other", "keep")) is not None
        assert await challenge.consume(db, fresh, session)


@pytest.mark.asyncio
async def test_hub_response_uses_authenticated_actor_and_rechecks_enabled(sqlite_db):
    from vera_hub.auth import AgentCtx
    from vera_hub.room_pairing import verify_response
    from vera_shared.hub.room_challenge import issue

    actor = AgentCtx(7, "actor", ())
    session = RoomLeaseInstanceRow(instance_id="a", epoch=2, client_info={"hub_client_id": 8})
    async with sqlite_db() as db:
        agent = HubAgentRow(id=7, name="actor", token_hash="fixture", access_generation=4)
        db.add(agent)
        key = await issue(db, session)
        assert await verify_response(db, session, actor, key) == ConfirmedBinding("a", 2, 7, 4)
        agent.enabled = False
        key = await issue(db, session)
        assert await verify_response(db, session, actor, key) is None


@pytest.mark.asyncio
async def test_room_approval_requires_matching_pending_proof(sqlite_db):
    from vera_hub.auth import AgentCtx
    from vera_hub.room_pairing import verify_response
    from vera_shared.hub.room_challenge import issue
    from vera_shared.room.hub_pairing import approve

    session = RoomLeaseInstanceRow(instance_id="a", epoch=1)
    async with sqlite_db() as db:
        db.add(HubAgentRow(id=7, name="actor", token_hash="fixture"))
        key = await issue(db, session)
        proof = await verify_response(db, session, AgentCtx(7, "actor", ()), key)
        assert proof
        assert not await approve(db, session, proof, same_owner=False, online=True)
        assert not await approve(db, session, replace(proof, epoch=2), same_owner=True, online=True)
        assert await approve(db, session, proof, same_owner=True, online=True)
        assert not await approve(db, session, proof, same_owner=True, online=True)



@pytest.mark.asyncio
@pytest.mark.parametrize("expires", [None, "later", False, 0, 9999999999])
async def test_invalid_pending_deadline_never_confirms(sqlite_db, expires):
    from dataclasses import asdict

    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    from vera_shared.room.hub_pairing import PENDING, VERIFIED, approve

    session = RoomLeaseInstanceRow(instance_id="a", epoch=1)
    proof = ConfirmedBinding("a", 1, 7, 3)
    async with sqlite_db() as db:
        db.add(HubAgentRow(id=7, name="actor", token_hash="fixture", access_generation=3))
        db.add(Item(kind=PENDING, id="a", body={"proposal": asdict(proof), "expires": expires}))
        await db.flush()
        assert not await approve(db, session, proof, same_owner=True, online=True)
        assert await db.get(Item, (VERIFIED, "a")) is None


@pytest.mark.asyncio
async def test_room_pairing_rejects_foreign_or_stale_handle(sqlite_db):
    from vera_shared.room.hub_pairing import begin
    from vera_shared.room.lease_check import StaleInstance, _digest

    async with sqlite_db() as db:
        db.add(RoomLeaseInstanceRow(instance_id="a", epoch=1, principal="alice",
                                    secret_sha256=_digest("fixture")))
        await db.flush()
        for who, handle in [("bob", "a~fixture"), ("alice", "a~stale")]:
            with pytest.raises(StaleInstance):
                await begin(db, who, handle)
        assert await begin(db, "alice", "a~fixture")


@pytest.mark.asyncio
async def test_passport_filters_epoch_and_revoked_grant(sqlite_db):
    from vera_shared.db.models_console import ConsoleStudioItemRow as Item
    from vera_shared.room.hub_pairing import VERIFIED, verified_clients

    async with sqlite_db() as db:
        agent = HubAgentRow(id=7, name="actor", token_hash="fixture", access_generation=2)
        db.add(agent)
        db.add(RoomLeaseInstanceRow(instance_id="a", epoch=3, principal="alice",
                                    secret_sha256="fixture"))
        db.add(Item(kind=VERIFIED, id="a", body={
            "instance_id": "a", "epoch": 3, "agent_id": 7, "access_generation": 2,
        }))
        await db.flush()
        assert await verified_clients(db, set()) == {}
        assert await verified_clients(db, {("a", 2)}) == {}
        assert await verified_clients(db, {("a", 3)}) == {}
        verified = await db.get(Item, (VERIFIED, "a"))
        verified.body = {**verified.body, "principal": "alice"}
        await db.flush()
        assert await verified_clients(db, {("a", 3)}) == {("a", 3): 7}
        agent.access_generation += 1
        await db.flush()
        assert await verified_clients(db, {("a", 3)}) == {}


@pytest.mark.asyncio
async def test_new_challenge_invalidates_previous_response_and_unused_secret(sqlite_db):
    from vera_hub.auth import AgentCtx
    from vera_hub.room_pairing import verify_response
    from vera_shared.room.hub_pairing import begin, confirm
    from vera_shared.room.lease_check import _digest

    async with sqlite_db() as db:
        session = RoomLeaseInstanceRow(instance_id="a", epoch=1, principal="alice",
                                       secret_sha256=_digest("fixture"))
        db.add_all([session, HubAgentRow(id=7, name="actor", token_hash="fixture")])
        await db.flush()
        actor = AgentCtx(7, "actor", ())
        first = await begin(db, "alice", "a~fixture")
        second = await begin(db, "alice", "a~fixture")
        assert await verify_response(db, session, actor, first) is None
        pending = await verify_response(db, session, actor, second)
        assert pending
        await begin(db, "alice", "a~fixture")
        assert not await confirm(db, "alice", "a~fixture", pending, same_owner=True, online=True)


@pytest.mark.asyncio
async def test_hub_resolves_only_current_challenge_origin(sqlite_db):
    from vera_hub.auth import AgentCtx
    from vera_hub.room_pairing import respond
    from vera_shared.hub.room_challenge import issue

    actor = AgentCtx(7, "actor", ())
    async with sqlite_db() as db:
        row = RoomLeaseInstanceRow(instance_id="room_a", principal="dot", epoch=1, secret_sha256="a" * 64)
        db.add_all([row, HubAgentRow(id=7, name="actor", token_hash="fixture", access_generation=3)])
        token = await issue(db, row)
        assert await respond(db, actor, "not-issued") is None
        assert await respond(db, actor, token) == ConfirmedBinding("room_a", 1, 7, 3)
        assert await respond(db, actor, token) is None
        token = await issue(db, row)
        row.epoch = 2
        await db.flush()
        assert await respond(db, actor, token) is None


@pytest.mark.asyncio
async def test_pairing_across_committed_room_hub_and_dashboard_transactions(sqlite_db):
    from vera_hub.auth import AgentCtx
    from vera_hub.room_pairing import respond
    from vera_shared.room.hub_pairing import begin, confirm, verified_clients
    from vera_shared.room.lease_check import _digest

    eligible = {("session_a", 1)}
    async with sqlite_db() as db:
        db.add_all([
            RoomLeaseInstanceRow(instance_id="session_a", principal="alice", epoch=1,
                                 secret_sha256=_digest("fixture")),
            HubAgentRow(id=7, name="actor", token_hash="fixture", access_generation=3),
        ])
        await db.flush()
        challenge = await begin(db, "alice", "session_a~fixture")
        await db.commit()
    async with sqlite_db() as db:
        proposal = await respond(db, AgentCtx(7, "actor", ()), challenge)
        assert proposal is not None
        await db.commit()
    async with sqlite_db() as db:
        assert not await verified_clients(db, eligible)
        assert await confirm(db, "alice", "session_a~fixture", proposal, same_owner=True, online=True)
        await db.commit()
    async with sqlite_db() as db:
        assert await verified_clients(db, eligible) == {("session_a", 1): 7}
        assert not await verified_clients(db, {("session_a", 2)})
        client = await db.get(HubAgentRow, 7)
        assert not client.allow
        client.access_generation += 1
        await db.commit()
    async with sqlite_db() as db:
        assert not await verified_clients(db, eligible)
