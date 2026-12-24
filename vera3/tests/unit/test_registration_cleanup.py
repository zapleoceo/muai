"""Archive of silent registrations: reversible, nothing is deleted, whoever still has work stays listed."""
from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard import watchdog_loop
from dashboard.console import session_release
from dashboard.console.registrations import registration_reference
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from vera_shared.control import REGISTRATION_ARCHIVE, SETTINGS
from vera_shared.db.models import AppControlRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.pm_presence import ARCHIVED_KEY
from vera_shared.room import questions, tasks
from vera_shared.room import registration_cleanup as cleanup
from vera_shared.room.lease_instances import (
    RegistrationConflict,
    register_instance,
    resolve_instance,
)
from vera_shared.room.passport_poll import after_write
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _office_at_work(sqlite_db):
    """The archive needs proof that the sources are alive: a fresh contact and a fresh card."""
    await register_instance(principal="watch", session="Watch")
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="fresh", title="t", status="done", created_by="watch",
                           updated_at=utc_naive_now()))
        await db.commit()


async def _silent(sqlite_db, principal="dot", hours=30.0, **kw):
    issued = await register_instance(principal=principal, **kw)
    async with sqlite_db() as db:
        await db.execute(update(Instance).where(Instance.instance_id == issued["instance_id"])
                         .values(last_seen_at=utc_naive_now() - timedelta(hours=hours)))
        await db.commit()
    return issued


async def _switch(sqlite_db, value):
    async with sqlite_db() as db:
        await db.merge(AppControlRow(key=REGISTRATION_ARCHIVE, value=str(value)))
        await db.commit()


async def _marked(sqlite_db):
    async with sqlite_db() as db:
        return sum(ARCHIVED_KEY in row.client_info for row in await db.scalars(select(Instance)))


async def _decisions(sqlite_db):
    async with sqlite_db() as db:
        return {d.instance_id: d.decision for d in await cleanup.build_plan(db)}


async def _decision(sqlite_db, issued):
    return (await _decisions(sqlite_db))[issued["instance_id"]]


async def _card(sqlite_db, issued, *, live=False, session=None, **fields):
    held = await tasks.claim(room="main", task_id="work", agent=issued["principal"], title="Работа",
                             lease_seconds=600, session=session, instance=issued["instance"])
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        if not live:
            row.lease_until = utc_naive_now() - timedelta(hours=20)
        for name, value in fields.items():
            setattr(row, name, value)
        await db.commit()
    return held


async def test_plan_names_every_reason_and_changes_nothing(sqlite_db):
    live = await register_instance(principal="dot", session="DOT", label="DOT")
    silent = await _silent(sqlite_db, session="Dev", label="Dev")
    old = await _silent(sqlite_db, "broker", hours=2, label="Worker")
    new = await register_instance(principal="broker", label="worker")
    quiet = await _silent(sqlite_db, hours=20, session="Night", label="Night")
    unnamed = [await _silent(sqlite_db, "codex", hours=h) for h in (2, 3)]
    got = await _decisions(sqlite_db)
    assert [got[x["instance_id"]] for x in (live, silent, old, new, quiet)] == [
        "keep:recent", "archive:expired", "archive:superseded", "keep:recent", "keep:recent"]
    assert {got[x["instance_id"]] for x in unnamed} == {"keep:recent"}  # No name, so not duplicates of each other.
    async with sqlite_db() as db:
        plan = await cleanup.build_plan(db)
        assert not [i for i in await db.scalars(select(Instance)) if ARCHIVED_KEY in i.client_info]
    summary = cleanup.plan_summary(plan)
    assert (summary["total"], summary["to_archive"], summary["listed"]) == (8, 2, 6)
    assert all(x["instance"] not in str(plan) for x in (live, silent, old, new))


async def test_a_card_a_lease_a_handoff_or_an_offer_keeps_a_long_silent_executor(sqlite_db):
    idle = await _silent(sqlite_db, session="Dev", label="Dev")
    assert await _decision(sqlite_db, idle) == "archive:expired"
    held = await _card(sqlite_db, idle, live=True, session="Dev")
    assert await _decision(sqlite_db, idle) == "keep:live_lease"
    await questions.ask(room="main", task_id="work", agent="dot", fencing_token=held["fencing_token"],
                        question="Какой вариант выбрать?", instance=idle["instance"])
    async with sqlite_db() as db:  # The lease ran out, the question is still open.
        (await db.get(RoomTaskRow, ("main", "work"))).lease_until = utc_naive_now() - timedelta(hours=9)
        await db.commit()
    assert await _decision(sqlite_db, idle) == "keep:open_card"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.holder_instance = row.holder_session = row.lease_holder = None
        row.responsible = "dev"
        await db.commit()
    assert await _decision(sqlite_db, idle) == "keep:open_card"  # Assigned by the session name only.
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.responsible, row.pending_handoff_to = None, "dot"
        await db.commit()
    assert await _decision(sqlite_db, idle) == "keep:pending_handoff"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.pending_handoff_to, row.status = None, "done"
        db.add(Reg(executor_id=idle["instance_id"], principal="dot", epoch=1, runtime="r", machine="m",
                   status="offline", last_seen_at=utc_naive_now() - timedelta(days=3)))
        await db.flush()
        db.add(OfficeOfferRow(offer_id="o", room="main", task_id="work", executor_id=idle["instance_id"], round=1,
                              offer_epoch=1, state="sent", expires_at=utc_naive_now() + timedelta(minutes=5)))
        await db.commit()
    assert await _decision(sqlite_db, idle) == "keep:pending_offer"
    async with sqlite_db() as db:
        (await db.get(OfficeOfferRow, "o")).expires_at = utc_naive_now() - timedelta(minutes=5)
        await db.commit()
    assert await _decision(sqlite_db, idle) == "archive:expired"


async def test_a_free_card_of_the_account_keeps_all_its_sessions(sqlite_db):
    dev = await _silent(sqlite_db, session="Dev")
    night = await _silent(sqlite_db, session="Night", hours=40)
    other = await _silent(sqlite_db, "codex", session="Dev2")

    async def card(**fields):
        async with sqlite_db() as db:
            await db.merge(RoomTaskRow(room="main", task_id="work", title="t", created_by="watch",
                                       updated_at=utc_naive_now(), **fields))
            await db.commit()
        got = await _decisions(sqlite_db)
        return [got[x["instance_id"]] for x in (dev, night, other)]

    kept, gone = "keep:open_card", "archive:expired"
    assert await card(status="open", responsible="DOT") == [kept, kept, gone]
    # A live lease names the only session that works on the card.
    live = {"lease_holder": "dot", "holder_instance": dev["instance_id"], "holder_session": "Dev"}
    assert await card(status="in_progress", responsible="dot", **live,
                      lease_until=utc_naive_now() + timedelta(minutes=5)) == ["keep:live_lease", gone, gone]
    # The lease is over: any session of the account may take the card again.
    assert await card(status="in_progress", responsible="dot", **live,
                      lease_until=utc_naive_now() - timedelta(minutes=5)) == [kept, kept, gone]
    assert await card(status="done", responsible="dot") == [gone, gone, gone]


async def test_owner_ban_stays_and_a_freed_name_goes_at_once(sqlite_db):
    banned = await _silent(sqlite_db, session="Off")
    async with sqlite_db() as db:
        db.add(Reg(executor_id=banned["instance_id"], principal="dot", epoch=1, runtime="r", machine="m",
                   status="disabled", last_seen_at=utc_naive_now() - timedelta(days=3)))
        await db.commit()
    freed = await register_instance(principal="dot", session="DOT", label="DOT")
    await session_release.free_session(registration_reference(freed["instance_id"], 1))
    got = await _decisions(sqlite_db)
    assert (got[banned["instance_id"]], got[freed["instance_id"]]) == ("keep:disabled", "archive:revoked")


async def test_archive_keeps_the_name_the_handle_and_history_and_the_agent_returns(sqlite_db):
    gone = await _silent(sqlite_db, session="DOT", label="DOT")
    await _card(sqlite_db, gone, session="DOT", status="done")
    async with sqlite_db() as db:
        events = await db.scalar(select(func.count()).select_from(RoomTaskEventRow))
    assert await cleanup.archive_inactive() == {"expired": 1}
    assert await cleanup.archive_inactive() == {}  # Idempotent.
    with pytest.raises(RegistrationConflict):  # Silence does not hand DOT's name to its neighbours.
        await register_instance(principal="dot", session="DOT", label="DOT")
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "work"))).holder_instance == gone["instance_id"]
        assert await db.scalar(select(func.count()).select_from(RoomTaskEventRow)) == events
        (entry,) = await db.scalars(select(Item.body).where(Item.kind == cleanup.AUDIT))
        assert (entry["reason"], entry["session"], entry["epoch"]) == ("expired", "DOT", 1)
        assert gone["instance"].split("~")[1] not in str(entry)
        assert (await resolve_instance(db, "dot", gone["instance"])).epoch == 1
    with writing_as(AGENT):
        await after_write("dot", gone["instance"])
    assert await _decision(sqlite_db, gone) == "keep:recent"
    async with sqlite_db() as db:
        await db.execute(update(Instance).where(Instance.principal == "dot").values(last_seen_at=utc_naive_now() - timedelta(days=2)))
        row = await db.get(Instance, gone["instance_id"], populate_existing=True)
        row.client_info = {k: v for k, v in row.client_info.items() if k != ARCHIVED_KEY}
        await db.commit()
    assert await cleanup.archive_inactive() == {"expired": 1}  # The same epoch may be archived again.


async def test_agents_list_hides_the_archive_and_the_overview_marks_it(sqlite_db):
    await register_instance(principal="dot", session="DOT", label="DOT")
    await _silent(sqlite_db, session="Dev", label="Dev")
    await _switch(sqlite_db, 1)
    await watchdog_loop.registration_cleanup_pass()
    async with client(console_app()) as http:
        agents = (await http.get("/console/api/agents")).json()
        overview = (await http.get("/console/api/overview")).json()
    assert [s["session_name"] for g in agents["accounts"] for s in g["sessions"]
            if s["session_name"] != "Watch"] == ["DOT"]
    assert (agents["counters"]["total"], agents["counters"]["archived"]) == (2, 1)
    # The owner still finds the archived one and can free its name.
    assert {r["session_name"]: r["archived"] for r in overview["registrations"]} == {
        "Watch": False, "DOT": False, "Dev": True}


async def test_a_marked_row_with_work_is_listed_even_while_silent(sqlite_db):
    idle = await _silent(sqlite_db, session="Dev", label="Dev")
    await _silent(sqlite_db, session="Gone", label="Gone")
    assert await cleanup.archive_inactive() == {"expired": 2}

    async def listed():
        async with client(console_app()) as http:
            agents = (await http.get("/console/api/agents")).json()
        return [s["session_name"] for g in agents["accounts"] for s in g["sessions"]
                if s["session_name"] != "Watch"]

    assert await listed() == []
    await _card(sqlite_db, idle, live=True, session="Dev")
    assert await listed() == ["Dev"]
    async with sqlite_db() as db:  # The lease is over, the card is still open.
        (await db.get(RoomTaskRow, ("main", "work"))).lease_until = utc_naive_now() - timedelta(hours=1)
        await db.commit()
    assert await listed() == ["Dev"]


async def test_archive_is_off_then_one_checked_batch_then_hourly(sqlite_db, monkeypatch):
    monkeypatch.setattr(cleanup.archive_inactive, "__defaults__", (2,))
    assert next(s for s in SETTINGS if s.key == REGISTRATION_ARCHIVE).default == "0"
    for n in range(5):
        await _silent(sqlite_db, session=f"s{n}")
    held = await _silent(sqlite_db, session="Busy")
    await _card(sqlite_db, held, live=True, session="Busy")

    async def passes(count=2):
        for _ in range(count):
            await watchdog_loop.registration_cleanup_pass()
        return await _marked(sqlite_db)

    assert await passes() == 0  # Not set.
    for value in (0, "on", 2):  # The hourly mode does not start before the checked batch.
        await _switch(sqlite_db, value)
        assert await passes() == 0
    await _switch(sqlite_db, 1)
    assert await passes(3) == 2  # One batch, then a stop.
    async with sqlite_db() as db:
        plan = await cleanup.build_plan(db)
        report = await cleanup.first_batch_readback(db, plan)
    protected = {"live_lease": 1, "open_card": 0, "pending_handoff": 0, "pending_offer": 0}
    assert cleanup.plan_summary(plan)["protected"] == report["protected_before"] == protected
    assert (report["archived"], report["candidates_before"], report["now"]) == (
        {"expired": 2}, 5, {"keep:archived": 2})
    await _switch(sqlite_db, 2)
    assert await passes(1) == 4
    assert await passes(2) == 5
    assert await _decision(sqlite_db, held) == "keep:live_lease"


async def _no_data(db, monkeypatch):
    await db.execute(delete(RoomTaskRow))


async def _stale_cards(db, monkeypatch):
    await db.execute(update(RoomTaskRow).values(updated_at=utc_naive_now() - timedelta(days=2)))


async def _stale_contacts(db, monkeypatch):
    await db.execute(update(Instance).values(last_seen_at=utc_naive_now() - timedelta(days=2)))


async def _partial_data(db, monkeypatch):
    db.add(RoomTaskRow(room="main", task_id="lost", title="t", status="in_progress", created_by="watch",
                       holder_instance="li_missing", updated_at=utc_naive_now()))


async def _unnamed_lease(db, monkeypatch):
    db.add(RoomTaskRow(room="main", task_id="lost", title="t", status="in_progress", created_by="watch",
                       lease_holder="dot", lease_until=utc_naive_now() + timedelta(minutes=5),
                       updated_at=utc_naive_now()))


async def _source_error(db, monkeypatch):
    async def broken(*_):
        raise OperationalError("select", {}, Exception("connection lost"))
    monkeypatch.setattr(cleanup, "obligations", broken)


@pytest.mark.parametrize(("spoil", "why"), [
    (_no_data, "no_data"), (_stale_cards, "stale_data"), (_stale_contacts, "stale_data"),
    (_partial_data, "partial_data"), (_unnamed_lease, "partial_data"), (_source_error, "source_error")])
async def test_without_reliable_data_counts_are_unknown_and_nothing_is_archived(sqlite_db, monkeypatch, spoil, why):
    await _silent(sqlite_db, session="Dev", hours=50)
    async with sqlite_db() as db:
        report, _plan = await cleanup.cleanup_report(db)
        assert report["to_archive"] == 1 and report["protected"]["live_lease"] == 0  # Known before the damage.
        await spoil(db, monkeypatch)
        await db.commit()
    async with sqlite_db() as db:
        report, plan = await cleanup.cleanup_report(db)
    assert report == {"unknown": why, "total": "неизвестно", "to_archive": "неизвестно", "listed": "неизвестно",
                      "protected": dict.fromkeys(cleanup.PROTECTED, "неизвестно")}
    assert plan == []
    await _switch(sqlite_db, 1)
    await watchdog_loop.registration_cleanup_pass()
    async with sqlite_db() as db:
        db.add(Item(kind=cleanup.FIRST_BATCH[0], id=cleanup.FIRST_BATCH[1], body={"instances": []}))
        await db.commit()
    await _switch(sqlite_db, 2)
    await watchdog_loop.registration_cleanup_pass()
    assert await _marked(sqlite_db) == 0


async def test_two_parallel_checked_batches_leave_one(sqlite_db):
    for n in range(4):
        await _silent(sqlite_db, session=f"s{n}")
    assert await cleanup.archive_inactive(2, first=True) == {"expired": 2}
    with pytest.raises(IntegrityError):  # The second one passed the check before the first was committed.
        await cleanup.archive_inactive(2, first=True)
    assert await _marked(sqlite_db) == 2


async def test_one_pass_is_bounded(sqlite_db):
    for n in range(5):
        await _silent(sqlite_db, session=f"s{n}")
    assert await cleanup.archive_inactive(limit=2) == {"expired": 2}
    assert await cleanup.archive_inactive() == {"expired": 3}
