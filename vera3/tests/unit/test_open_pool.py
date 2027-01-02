"""Any briefed and listening session can take work of any project. Personal cards stay with Duet and DOT."""
from datetime import timedelta

import pytest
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
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery, selection
from vera_shared.office import pm_owner_choice, pm_presence
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.routing.project_key import access_key
from vera_shared.room import office_rules, task_queue
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
WORKERS = ("claude", "claude-duet", "codex", "dot", "other")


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


async def _offer(sqlite_db, key="work", project="Vera", responsible=SERVER_DISPATCHER):
    row = task(key)
    row.project, row.responsible = project, responsible
    await add(sqlite_db, row)
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        item = Item(kind=jobs.DELIVERY, id=key, body={
            "id": key, "room": "main", "task": key, "state": "queued", "at": jobs.stamp(now)})
        db.add(item)
        await delivery._advance(db, item, row, now, server_dispatcher=responsible == SERVER_DISPATCHER)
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
    ("claude", "Fresh", "listener"), ("claude", "Fresh", "consent"), ("claude", "PM_Extra", None),
    ("claude", "Acer_Vera", None),
])
async def test_incomplete_or_service_session_stays_out(sqlite_db, principal, name, missing):
    await _join(sqlite_db, principal, name, missing=missing)
    assert await _offer(sqlite_db) == (SERVER_DISPATCHER, "waiting_executor")


@pytest.mark.parametrize("granted", [True, False])
@pytest.mark.parametrize(("key", "project"), [
    ("vera-inbox-7", "Vera"), ("vera-inbox-8", "Veranda"), ("work", "SIM"), ("work", "Other"), ("work", None)])
async def test_cards_of_every_project_reach_the_pool(sqlite_db, key, project, granted):
    joined = await _join(sqlite_db, "claude", "Fresh")
    if granted and project:
        await add(sqlite_db, _grant(access_key(project), "codex"))
    assert await _offer(sqlite_db, key, project) == ("Fresh", "sent")
    taken = await task_queue.next_task(room="main", agent="claude", project=None, session="Fresh",
                                       account=None, instance=joined["instance"], lease_seconds=120)
    assert taken["task_id"] == key


@pytest.mark.parametrize("listener", [True, False])
async def test_a_card_pm_has_led_goes_to_a_free_executor_and_never_to_a_coordinator(sqlite_db, listener):
    if listener:
        await _join(sqlite_db, "claude", "Fresh")
    expected = ("Fresh", "sent") if listener else (SERVER_DISPATCHER, "waiting_executor")
    assert await _offer(sqlite_db, responsible=pm_owner_choice.PM_WAITING_ASSIGNEE) == expected


async def test_voice_request_keeps_its_own_intake(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, "help-vc-7") == (SERVER_DISPATCHER, "waiting_executor")


async def test_project_grant_ranks_first_and_blocks_nobody(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    await _join(sqlite_db, "codex", "Zeta")
    await add(sqlite_db, _grant("muai", "codex"))
    for flags, expected in (({}, ["Zeta"]), ({"common_pool": True}, ["Zeta", "Fresh"]),
                            ({"standby": True}, ["Zeta", "Fresh"])):
        async with sqlite_db() as db:
            assert list(await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле", **flags)) == expected


async def test_server_executor_stays_in_its_configured_projects(sqlite_db):
    await _join(sqlite_db, "broker-claude", "Worker")
    assert await _offer(sqlite_db) == (SERVER_DISPATCHER, "waiting_executor")
    await add(sqlite_db, _grant("muai", "broker-claude"))
    assert await _offer(sqlite_db, "foreign", "SIM") == (SERVER_DISPATCHER, "waiting_executor")
    assert await _offer(sqlite_db, "configured") == ("Worker", "sent")


async def test_pool_follows_the_projects_own_sessions(sqlite_db):
    await _join(sqlite_db, "dot", "Acer_Vera")
    await _join(sqlite_db, "claude", "Fresh")
    for pool, expected in ((False, ["Acer_Vera"]), (True, ["Acer_Vera", "Fresh"])):
        async with sqlite_db() as db:
            assert list(await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле", common_pool=pool)) == expected


@pytest.mark.parametrize("project", ["personal", "family"])
@pytest.mark.parametrize("grant", [(), ("dot",), ("claude", "other")])
@pytest.mark.parametrize("flags", [{}, {"common_pool": True}, {"standby": True}])
async def test_private_card_asks_duet_and_dot_first_and_then_the_pool(sqlite_db, project, grant, flags):
    for principal in WORKERS:
        await _join(sqlite_db, principal, "Dev-" + principal)
    await _join(sqlite_db, "dot", "DOT")
    if grant:
        await add(sqlite_db, _grant(project, *grant))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), project, "Поле", **flags)
    keepers, others = {"Dev-claude-duet", "DOT"}, {"Dev-" + name for name in WORKERS} - {"Dev-claude-duet"}
    if not flags:  # without the pool only the project's own sessions and the keepers are asked
        assert keepers <= set(routes) <= keepers | {"Dev-" + name for name in grant}
    else:
        assert set(routes) == keepers | others
    if "standby" not in flags and not grant:
        assert set(list(routes)[:2]) == keepers


@pytest.mark.parametrize(("project", "missing", "paused", "routed"), [
    ("Vera", None, False, True), ("Vera", "listener", False, False),
    ("Vera", None, True, False), ("personal", None, False, True),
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
        routes = await selection.pm_routes(db, utc_naive_now(), project, "Поле")
        assert list(routes) == ([name] if routed else [])
