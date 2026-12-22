"""Any briefed and listening Claude or Codex session can take ordinary work. Nothing else widens."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import delivery, jobs, selection
from office_pm_helpers import listening
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_pm_complexity import SONNET
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_presence
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import office_rules, task_queue
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
WORKERS = ("claude", "claude-duet", "codex", "dot")


async def _join(sqlite_db, principal, name, *, missing=None):
    """Registration, rules, passport and a Room poll, as the server records them."""
    joined = await register_instance(principal=principal, label=name, session=name,
                                     client_info={"executor_model": SONNET})
    async with sqlite_db() as db:
        inst = await db.get(Instance, joined["instance_id"])
        info = {**inst.client_info, "rules_version": office_rules.VERSION, "rules_digest": office_rules.DIGEST,
                "rules_epoch": inst.epoch, pm_presence.POLL_KEY: {
                    "epoch": inst.epoch, "reported": True, "due": "9999"}}
        if missing == "rules":
            info["rules_version"] -= 1
        if missing == "passport":
            info[pm_presence.POLL_KEY] = {"epoch": inst.epoch, "reported": False}
        if missing == "epoch":
            info["rules_epoch"] = inst.epoch - 1
        inst.client_info = info
        if missing != "listener":
            listening(inst, utc_naive_now(), pool=missing != "consent")
    if missing == "listener":
        await add(sqlite_db, here(name, principal))
    return joined


def _grant(project, *names):
    return Grant(room="main", project=project, principals=list(names), version=1,
                 changed_by="owner", reason="synthetic")


async def _offer(sqlite_db, key="work", project="Vera"):
    row = task(key)
    row.project, row.responsible = project, SERVER_DISPATCHER
    await add(sqlite_db, row)
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        item = Item(kind=jobs.DELIVERY, id=key, body={
            "id": key, "room": "main", "task": key, "state": "queued", "at": jobs.stamp(now)})
        db.add(item)
        await delivery._advance(db, item, row, now, server_dispatcher=True)
        return row.responsible, item.body["state"]


@pytest.mark.parametrize("principal", WORKERS)
async def test_briefed_listener_is_offered_and_can_take_ordinary_work(sqlite_db, principal):
    joined = await _join(sqlite_db, principal, "Fresh-1")
    assert await _offer(sqlite_db) == ("Fresh-1", "sent")
    async with sqlite_db() as db:
        assert (await db.scalars(select(RoomMessageRow.to_agent))).all() == [principal]
    taken = await task_queue.next_task(room="main", agent=principal, project=None, session="Fresh-1",
                                       account=None, instance=joined["instance"], lease_seconds=120)
    assert taken["task_id"] == "work" and taken["lease_holder"] == principal


@pytest.mark.parametrize(("principal", "name", "missing"), [
    ("claude", "Fresh", "rules"), ("claude", "Fresh", "epoch"), ("claude", "Fresh", "passport"),
    ("claude", "Fresh", "listener"), ("claude", "Fresh", "consent"), ("other", "Fresh", None), ("claude", "PM_Extra", None),
    ("claude", "Acer_Vera", None),
])
async def test_incomplete_or_service_session_stays_out(sqlite_db, principal, name, missing):
    await _join(sqlite_db, principal, name, missing=missing)
    assert await _offer(sqlite_db) == (SERVER_DISPATCHER, "waiting_executor")


@pytest.mark.parametrize(("key", "project"), [
    ("vera-inbox-7", "Vera"), ("help-vc-7", "Vera"), ("work", "Other"), ("work", None), ("work", "SIM")])
async def test_incoming_voice_and_other_cards_are_not_opened(sqlite_db, key, project):
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, key, project) == (SERVER_DISPATCHER, "waiting_executor")


@pytest.mark.parametrize("access_required", [True, False])
async def test_project_grant_still_decides(sqlite_db, access_required):
    await _join(sqlite_db, "claude", "Fresh")
    await add(sqlite_db, _grant("vera", "codex"))
    async with sqlite_db() as db:
        assert not await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле", common_pool=True,
                                             access_required=access_required)
        assert not await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле", standby=True, access_required=True)


async def test_pool_follows_the_projects_own_sessions(sqlite_db):
    await _join(sqlite_db, "dot", "Acer_Vera")
    await _join(sqlite_db, "claude", "Fresh")
    for pool, expected in ((False, ["Acer_Vera"]), (True, ["Acer_Vera", "Fresh"])):
        async with sqlite_db() as db:
            assert list(await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле", access_required=False,
                                                  common_pool=pool)) == expected


@pytest.mark.parametrize("project", ["personal", "family"])
@pytest.mark.parametrize("grant", [(), ("dot",), ("claude-duet",)])
@pytest.mark.parametrize("flags", [{}, {"common_pool": True}, {"standby": True}])
async def test_pool_never_opens_a_private_card(sqlite_db, project, grant, flags):
    for principal in WORKERS:
        await _join(sqlite_db, principal, "Dev-" + principal)
    if grant:
        await add(sqlite_db, _grant(project, *grant))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), project, "Поле", access_required=True, **flags)
    # Duet is the only one of the four that was admitted before. A pool of reserves never adds to that.
    allowed = [] if grant == ("dot",) or grant and "standby" in flags else ["Dev-claude-duet"]
    assert list(routes) == allowed


@pytest.mark.parametrize(("project", "missing", "paused", "routed"), [
    ("Vera", None, False, True), ("Vera", "listener", False, False),
    ("Vera", None, True, False), ("personal", None, False, False),
])
async def test_expired_probe_does_not_hide_a_live_listener(sqlite_db, project, missing, paused, routed):
    principal, name = ("claude-duet", "Duet") if project == "personal" else ("dot", "Acer_Vera")
    joined = await _join(sqlite_db, principal, name, missing=missing)
    now = utc_naive_now()
    await add(sqlite_db, Reg(executor_id=joined["instance_id"], principal=principal, epoch=joined["epoch"],
                             runtime="Room MCP", machine="acer", status="ready",
                             ready_until=now - timedelta(minutes=1),
                             paused_until=now + timedelta(minutes=5) if paused else None))
    async with sqlite_db() as db:
        # A private card keeps the previous rule: an expired probe still hides the session.
        routes = await selection.pm_routes(db, utc_naive_now(), project, "Поле", access_required=False)
        assert list(routes) == ([name] if routed else [])
