"""Server executors get their own grant without closing the common pool of the project."""
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from dashboard.console.inbox import selection
from sqlalchemy import select
from test_device_mentions import _deliver, _intake
from test_inbox_dispatch import add
from test_open_pool import _grant, _join, _offer
from test_pool_rules import _claim
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import common_pool, pm_access, pm_models
from vera_shared.office.dispatch import live, shadow
from vera_shared.office.dispatch.accept import office_accept
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.ports.executor import OfferLost
from vera_shared.office.registry.access_probes import PgAccessProbes
from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    register_workspace,
    revoke_workspace,
)
from vera_shared.room.lease_instances import resolve_instance
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from office_access_kit import PATH, REPO, answer
from office_e4_synthetic import ready_executor, router, set_policy

BROKER = "broker-claude"
CLOSED = (SERVER_DISPATCHER, "waiting_executor")


async def _history(sqlite_db, project, *versions):
    """Every version of the project grant, oldest first."""
    for number, names in enumerate(versions, 1):
        row = _grant(project, *names)
        row.version = number
        await add(sqlite_db, row)


async def _workspace(project, principal=BROKER, ident="ws-server"):
    # The synthetic executor says hello from "acer". The machine only has to be the same one here.
    await register_workspace(WorkspaceGrant(ident, "main", project, REPO, principal, "acer", PATH),
                             by="owner", reason="synthetic")


async def _prove(handle):
    probes, now = PgAccessProbes("main"), datetime.now(UTC)
    probe = await probes.issue(BROKER, handle, "ws-server", "Office", now)
    await probes.answer(BROKER, handle, answer(probe), now)


async def _broker(sqlite_db, *, proof=True):
    """A ready server executor of Office with its grant, workspace and, if asked, a fresh proof."""
    handle = await ready_executor(BROKER)
    await set_policy(sqlite_db, [BROKER])
    await _workspace("Office")
    if proof:
        await _prove(handle)
    return handle


@pytest.fixture
def canary(monkeypatch):
    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{BROKER}:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")


def test_marker_covers_only_server_executors():
    assert pm_access.is_broker("broker-codex") and not pm_access.is_broker("claude")
    assert common_pool.PROJECTS == pm_access.POOL_PROJECTS


@pytest.mark.asyncio
@pytest.mark.parametrize(("card", "grant"), [
    ("Vera", "vera"), ("muai", "vera"), ("Vera", "muai"), ("Office", "office"), ("academy", "academy")])
async def test_broker_only_policy_keeps_the_pool_open(sqlite_db, card, grant):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _history(sqlite_db, grant, ["broker-codex"], [BROKER, "broker-codex"])
    await _workspace(grant)
    assert await _offer(sqlite_db, project=card) == ("Fresh", "sent")
    assert (await _claim(joined))["lease_holder"] == "claude"


@pytest.mark.asyncio
@pytest.mark.parametrize("versions", [
    ([BROKER, "claude"],), (["claude"], [BROKER]), ([BROKER, "claude"], [BROKER]), ([],), ([BROKER], []),
    ([BROKER], [], [BROKER])])
async def test_people_or_empty_versions_keep_the_project_closed(sqlite_db, versions):
    await _join(sqlite_db, "codex", "Fresh")
    await _history(sqlite_db, "vera", *versions)
    async with sqlite_db() as db:
        assert await pm_access.configured(db, "Vera") and not await pm_access.broker_only(db, "Vera")
    assert await _offer(sqlite_db) == CLOSED


@pytest.mark.asyncio
async def test_damaged_version_keeps_the_project_closed(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    row = _grant("vera")
    row.principals = BROKER  # A string, not a list.
    await add(sqlite_db, row)
    assert await _offer(sqlite_db) == CLOSED


@pytest.mark.asyncio
async def test_people_policy_under_the_other_spelling_still_decides(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    await _history(sqlite_db, "vera", [BROKER])
    await _history(sqlite_db, "muai", ["codex"])
    assert await _offer(sqlite_db) == CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_workspace_of_a_person_keeps_the_project_closed(sqlite_db, revoked):
    await _join(sqlite_db, "claude", "Fresh")
    await _history(sqlite_db, "vera", [BROKER])
    await _workspace("vera")
    await _workspace("vera", "codex", "ws-person")
    if revoked:
        await revoke_workspace("ws-person", by="owner", reason="synthetic")
    assert await _offer(sqlite_db) == CLOSED


@pytest.mark.asyncio
async def test_workspace_without_a_grant_keeps_the_project_closed(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    await _workspace("vera")
    assert await _offer(sqlite_db) == CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["personal", "family", "sim", "aibroker"])
async def test_other_projects_keep_the_strict_rule(sqlite_db, project):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _history(sqlite_db, project, [BROKER])
    async with sqlite_db() as db:
        assert await pm_access.configured(db, project)
        assert not await pm_access.can_execute(db, project, joined["instance_id"], utc_naive_now(), trusted=True)


@pytest.mark.asyncio
async def test_late_broker_grant_does_not_withdraw_an_open_offer(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db) == ("Fresh", "sent")
    await _history(sqlite_db, "vera", [BROKER])
    assert (await _claim(joined))["lease_holder"] == "claude"


@pytest.mark.asyncio
async def test_the_projects_own_sessions_stay_first(sqlite_db):
    await _join(sqlite_db, "dot", "Acer_Vera")
    await _join(sqlite_db, "claude", "Fresh")
    await _history(sqlite_db, "vera", [BROKER])
    await _workspace("vera")
    for pool, expected in ((False, ["Acer_Vera"]), (True, ["Acer_Vera", "Fresh"])):
        async with sqlite_db() as db:
            assert list(await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле", access_required=True,
                                                  common_pool=pool)) == expected


@pytest.mark.asyncio
async def test_device_card_still_reaches_the_projects_own_session(sqlite_db, monkeypatch):
    # The workspace of a server executor proves nothing about a laptop, so no card is bound to one.
    await _join(sqlite_db, "claude", "Fresh")
    await _join(sqlite_db, "dot", "Acer_Vera")
    await _history(sqlite_db, "vera", [BROKER])
    await _workspace("vera")
    async with sqlite_db() as db:
        assert not await pm_access.verifiable(db, "Vera")
    key = await _intake(sqlite_db, monkeypatch, "Проверь звук на Acer.")
    assert await _deliver(sqlite_db, key) == ("Acer_Vera", "sent", "")


@pytest.mark.asyncio
async def test_person_cannot_use_the_workspace_of_a_broker(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _history(sqlite_db, "vera", [BROKER])
    await _workspace("vera")
    async with sqlite_db() as db:
        ident, now = joined["instance_id"], utc_naive_now()
        assert await pm_access.can_execute(db, "Vera", ident, now, trusted=True)
        assert not await pm_access.can_execute(db, "Vera", ident, now, trusted=True, workspace_id="ws-server")


async def _admitted(sqlite_db, handle, responsible):
    """Access itself, the screen before an offer and the check at the lease boundary."""
    async with sqlite_db() as db:
        row, now = await db.get(RoomTaskRow, ("main", "work")), utc_naive_now()
        row.responsible = responsible
        await db.flush()
        ident = await resolve_instance(db, BROKER, handle)
        return (await pm_access.can_execute(db, "Office", ident.instance_id, now, trusted=True),
                bool(await common_pool.screen(db, row, (ident.instance_id,), now)),
                await pm_models.refusal(db, row, now, BROKER, None, ident) is None)


@pytest.mark.asyncio
async def test_broker_is_refused_until_its_workspace_is_proven(sqlite_db, canary):
    handle = await _broker(sqlite_db, proof=False)
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, project="Office") == ("Fresh", "sent")
    assert await live.offer_due(router(), "main", "work") == 0
    assert await _admitted(sqlite_db, handle, "Fresh") == (False, False, False)
    # Outside the pool offer the screen is skipped, but the lease boundary still refuses.
    assert (await _admitted(sqlite_db, handle, SERVER_DISPATCHER))[2] is False
    await _prove(handle)
    assert await _admitted(sqlite_db, handle, "Fresh") == (True, True, True)
    assert await _admitted(sqlite_db, handle, SERVER_DISPATCHER) == (True, True, True)


@pytest.mark.asyncio
async def test_broker_without_any_policy_is_refused(sqlite_db):
    handle = await ready_executor(BROKER)
    async with sqlite_db() as db:
        ident = await resolve_instance(db, BROKER, handle)
        assert not await pm_access.can_execute(db, "Office", ident.instance_id, utc_naive_now(), trusted=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["broker", "pool"])
async def test_pool_request_and_broker_offer_give_one_lease(sqlite_db, canary, first):
    handle = await _broker(sqlite_db)
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, project="Office") == ("Fresh", "sent")
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).created_at = utc_naive_now()
    assert await live.offer_due(router(), "main", "work") == 1
    async with sqlite_db() as db:
        offer = await db.scalar(select(Offer).where(Offer.task_id == "work", Offer.state == "sent"))
    if first == "broker":
        await office_accept(BROKER, handle, offer.offer_id, offer.offer_epoch)
        with pytest.raises(TaskBusy):
            await _claim(joined)
    else:
        await _claim(joined)
        with pytest.raises(OfferLost):
            await office_accept(BROKER, handle, offer.offer_id, offer.offer_epoch)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        assert (row.lease_holder, row.fencing_token) == (BROKER if first == "broker" else "claude", 1)
