"""DOT is one executor under the accounts codex and dot. A request names the account that really works."""
from datetime import timedelta

import pytest
from dashboard.console.project_catalog import GROUPS
from office_pm_helpers import listening
from sqlalchemy import select
from test_device_delivery import _setup
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _join, _offer
from test_pm_complexity import SOL
from test_pool_rules import _step
from test_private_recipients import _next
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery, pickup_backoff, selection
from vera_shared.office import pm_presence
from vera_shared.room import personal, queue_addressing
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("posted", [True, False])
@pytest.mark.parametrize("account", ["codex", "dot"])
async def test_first_request_and_ticket_name_the_same_account(sqlite_db, account, posted):
    joined = await _join(sqlite_db, account, "DOT")
    row, now = task("work"), utc_naive_now()
    row.project, row.responsible = "Vera", "DOT"
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "queued", "at": jobs.stamp(now)}))
    if posted:
        await selection.request_pickup("work", "DOT", account)
    assert await _step(sqlite_db, utc_naive_now()) == ("DOT", "sent")
    async with sqlite_db() as db:
        assert (await db.scalars(select(Message.to_agent).where(Message.task_id == "work"))).all() == [account]
        assert (await db.get(Item, (jobs.DELIVERY, "work"))).body["recipient"] == account
    assert (await _next(joined, account, "DOT"))["task_id"] == "work"


async def test_request_to_the_previous_assignee_does_not_block_the_new_one(sqlite_db):
    await _join(sqlite_db, "codex", "DOT")
    row, now = task("work"), utc_naive_now()
    row.project, row.responsible = "Vera", "Acer_Vera"
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "queued", "at": jobs.stamp(now)}))
    await selection.request_pickup("work", "DOT", "codex")
    assert await _step(sqlite_db, utc_naive_now()) == ("Acer_Vera", "sent")
    async with sqlite_db() as db:
        sent = (await db.scalars(select(Message.to_agent).where(Message.task_id == "work").order_by(Message.id))).all()
        assert sent == ["codex", "dot"]


async def test_device_ticket_names_the_dot_on_that_device(sqlite_db, monkeypatch):
    key, ident, _, epoch, _ = await _setup(sqlite_db, monkeypatch, "Acer")
    async with sqlite_db() as db:
        for model in (Instance, Reg, Proof, Workspace):
            for row in await db.scalars(select(model)):
                row.principal = "dot"
        for row in await db.scalars(select(Grant)):
            row.principals = ["dot"]
        inst = await db.get(Instance, ident)
        inst.client_info = {**inst.client_info, "session": "DOT", pm_presence.LISTENER: {
            **inst.client_info[pm_presence.LISTENER], "session": "DOT"}}
    await _join(sqlite_db, "codex", "DOT")
    now = utc_naive_now()
    ticket = Item(kind=jobs.DELIVERY, id="dot-device", body={"id": key, "room": "main", "task": key, "at": now.isoformat()})
    async with sqlite_db() as db:
        db.add(ticket)
        card = await db.get(Task, ("main", key))
        await delivery._advance(db, ticket, card, now, server_dispatcher=True)
        assert (card.responsible, ticket.body["state"], ticket.body["recipient"]) == ("DOT", "sent", "dot")
        await db.flush()
        assert not await queue_addressing._delivery_reserved(db, card, now, LeaseIdentity(ident, epoch))


@pytest.mark.parametrize("project", ["personal", "Vera"])
@pytest.mark.parametrize("both", [True, False])
@pytest.mark.parametrize(("chosen", "other"), [("codex", "dot"), ("dot", "codex")])
async def test_two_dots_are_one_executor(sqlite_db, project, both, chosen, other):
    joined = {name: await _join(sqlite_db, name, "DOT", missing=None if both or name == chosen else "listener")
              for name in (chosen, other)}
    now = utc_naive_now()
    async with sqlite_db() as db:
        second = await db.get(Instance, joined[other]["instance_id"])
        second.client_info = {**second.client_info, "executor_model": SOL}
        if both:
            listening(second, now - timedelta(seconds=20), pool=True)
    assert await _offer(sqlite_db, "work", project) == ("DOT", "sent")
    async with sqlite_db() as db:
        assert (await db.scalars(select(Message.to_agent).where(Message.task_id == "work"))).all() == [chosen]
        routes = await selection.pm_routes(db, utc_naive_now(), "personal", "Поле", skip_task="work", account=other)
        # An outstanding request stays with its account while both listen.
        assert routes["DOT"].principal == (other if both else chosen)
    assert (await _next(joined[chosen], chosen, "DOT"))["task_id"] == "work"


@pytest.mark.parametrize("project", ["personal", "Vera"])
async def test_misses_of_one_dot_do_not_hold_back_the_other(sqlite_db, project):
    joined = {name: await _join(sqlite_db, name, "DOT") for name in ("codex", "dot")}
    now, missed = utc_naive_now(), utc_naive_now() - timedelta(minutes=5)
    row = task("work")
    row.project, row.responsible = project, "Server_Dispatcher"
    async with sqlite_db() as db:
        found = (await pickup_backoff._bindings(db, ["DOT"]))["DOT"]
        listening(await db.get(Instance, joined["dot"]["instance_id"]), now - timedelta(seconds=20), pool=True)
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "waiting_executor", "at": jobs.stamp(missed),
        "target": "Server_Dispatcher", "unanswered": ["DOT"], "unanswered_at": {"DOT": jobs.stamp(missed)},
        pickup_backoff.MISSES: {"DOT": {"count": 3, "at": jobs.stamp(missed), "accounts": ["codex"],
                                        "binding": pickup_backoff._binding(found)}}}))
    assert await _step(sqlite_db, utc_naive_now()) == ("DOT", "sent")
    assert await _step(sqlite_db, utc_naive_now()) == ("DOT", "sent")
    async with sqlite_db() as db:
        assert (await db.scalars(select(Message.to_agent).where(Message.task_id == "work"))).all() == ["dot"]
        body = (await db.get(Item, (jobs.DELIVERY, "work"))).body
        card = await db.get(Task, ("main", "work"))
        late = utc_naive_now()
        # Once both have missed it, the common pause applies.
        both = await pickup_backoff.assess(db, card, body, {"DOT": late}, late)
        assert both.exhausted == ["DOT"] and not both.avoid


async def test_private_projects_match_the_catalog():
    names = {name.casefold() for group in GROUPS if group.key in {"personal", "family"}
             for name in (group.key, group.label, *group.aliases)}
    assert names == personal.PRIVATE_PROJECTS
    assert not any(personal.private_project(group.key) for group in GROUPS if group.key not in {"personal", "family"})
