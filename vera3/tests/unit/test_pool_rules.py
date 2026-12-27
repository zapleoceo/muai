"""Pool offers stay valid until the lease: one project key, limits per account, consent and late changes."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from office_pm_helpers import listening, quota
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _grant, _join, _offer
from test_room_passport_poll import ctx
from vera_mcp.office_passport_types import ModelClaim
from vera_mcp.room_enrollment import room_rules_ack
from vera_mcp.room_inbox_wait import room_inbox_wait
from vera_mcp.room_instance_tools import room_executor_register
from vera_mcp.room_passport import room_executor_report
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery, delivery_issue, pool_limits, selection
from vera_shared.office import common_pool
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import task_queue, task_update, tasks
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MODEL = "claude-sonnet-5-5"


async def _claim(joined, key="work", agent="claude", session="Fresh"):
    return await tasks.claim(room="main", task_id=key, agent=agent, session=session,
                             instance=joined["instance"], lease_seconds=120)


async def _step(sqlite_db, now, key="work"):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        item = await db.get(Item, (jobs.DELIVERY, key))
        await delivery._advance(db, item, row, now, server_dispatcher=True)
        return row.responsible, item.body["state"]


def test_directory_covers_every_named_session():
    assert set(common_pool.DIRECTORY) >= selection.PROFILES
    assert delivery_issue.PRINCIPALS == common_pool.DIRECTORY


@pytest.mark.parametrize("project", ["Vera", "vera", "VERA", "muai", "Muai"])
async def test_every_spelling_prefers_the_projects_own_session(sqlite_db, project):
    await _join(sqlite_db, "dot", "Acer_Vera")
    await _join(sqlite_db, "dot", "Acer_Panel")
    await _join(sqlite_db, "claude", "Fresh")
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), project, "Пульт", common_pool=True)
    assert list(routes) == ["Acer_Panel", "Acer_Vera", "Fresh"]
    target, _, _ = await selection.select_executor(project, "tech", "Поле")
    assert target == "Acer_Vera"


@pytest.mark.parametrize(("card", "grant"), [("muai", "vera"), ("Vera", "muai")])
async def test_grant_under_another_spelling_ranks_first(sqlite_db, monkeypatch, card, grant):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")  # offers exist only on the hand-out path
    await _join(sqlite_db, "claude", "Fresh")
    await _join(sqlite_db, "codex", "Zeta")
    await add(sqlite_db, _grant(grant, "codex"))
    assert await _offer(sqlite_db, project=card) == ("Zeta", "sent")


async def test_one_account_holds_a_limited_number_of_offers(sqlite_db):
    for number in range(4):
        await _join(sqlite_db, "claude", f"Fresh-{number}")
    results = [await _offer(sqlite_db, f"work-{number}") for number in range(4)]
    assert [state for _, state in results] == ["sent"] * pool_limits.OFFERS + ["waiting_executor"] * 2
    await _join(sqlite_db, "codex", "Other")
    assert await _offer(sqlite_db, "work-5") == ("Other", "sent")


async def test_misses_are_counted_for_the_account_until_it_accepts(sqlite_db):
    now, row = utc_naive_now(), task("work")
    ticket = {"pool": {"project": "vera"}, "recipient": "claude"}
    async with sqlite_db() as db:
        for number in range(pool_limits.MISSES):
            assert not await pool_limits.closed(db, "main", now)
            for _ in range(2):  # The same offer is counted once.
                await pool_limits.missed(db, row, ticket, now + timedelta(seconds=number))
        assert await pool_limits.closed(db, "main", now) == {"claude"}
        assert not await pool_limits.closed(db, "main", now + pool_limits.PAUSE + timedelta(minutes=1))
        await pool_limits.answered(db, ticket)
        assert not await pool_limits.closed(db, "main", now)
        await pool_limits.missed(db, row, {"recipient": "codex"}, now)
        assert await db.get(Item, (pool_limits.KIND, "codex")) is None


async def test_unanswered_offer_reaches_the_account_counter(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db) == ("Fresh", "sent")
    async with sqlite_db() as db:
        listening(await db.get(Instance, joined["instance_id"]), utc_naive_now() + timedelta(seconds=1), pool=True)
    await _step(sqlite_db, utc_naive_now() + delivery_issue.ACK + timedelta(seconds=1))
    async with sqlite_db() as db:
        assert (await db.get(Item, (pool_limits.KIND, "claude"))).body["count"] == 1


@pytest.mark.parametrize("via", ["claim", "next"])
async def test_card_that_turns_out_personal_closes_the_offer_before_the_lease(sqlite_db, via):
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db) == ("Fresh", "sent")
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).project = "personal"
    if via == "claim":
        with pytest.raises(TaskBusy, match="Личный контур"):
            await _claim(joined)
    else:
        assert not await task_queue.next_task(room="main", agent="claude", project=None, session="Fresh",
                                              account=None, instance=joined["instance"], lease_seconds=120)
    # The request itself is withdrawn before its deadline.
    assert await _step(sqlite_db, utc_naive_now() + timedelta(seconds=5)) == (SERVER_DISPATCHER, "waiting_executor")


@pytest.mark.parametrize("name", ["claude", "codex"])
async def test_late_grant_keeps_the_offer(sqlite_db, name):
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db) == ("Fresh", "sent")
    await add(sqlite_db, _grant("vera", name))
    assert await _step(sqlite_db, utc_naive_now() + timedelta(seconds=5)) == ("Fresh", "sent")
    assert (await _claim(joined))["lease_holder"] == "claude"


async def test_published_pm_card_records_the_pool_and_survives_a_late_grant(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await add(sqlite_db, quota(joined["instance_id"], "claude", epoch=joined["epoch"]))
    row = {"id": "studio-1", "project": "Vera", "title": "Поле", "goal": "Поле", "event_id": None, "priority": 2,
           "trusted": False, "state": "running", "attempts": 1, "until": "9999", "sources": ["studio-1"],
           "brief": "Внутренняя оценка", "models": ["sonnet"], "qa_required": False,
           "work_estimate": {"hours": 1, "reason": "Доработка поля"}}
    await add(sqlite_db, Item(kind=office_pm.KIND, id="studio-1", body=row),
              Item(kind=jobs.DELIVERY, id="studio-1", body={
                  "room": "main", "task": "studio-1", "state": "queued", "at": jobs.stamp(utc_naive_now())}))
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, row)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "studio-1"))).responsible == "Fresh"
        assert (await db.get(Item, (jobs.DELIVERY, "studio-1"))).body["pool"]["project"] == "vera"
    await add(sqlite_db, _grant("vera", "codex"))
    assert (await _claim(joined, "studio-1"))["lease_holder"] == "claude"


@pytest.mark.parametrize("consent", [False, True])
async def test_real_onboarding_needs_consent_to_pool_work(sqlite_db, monkeypatch, consent):
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setenv("OFFICE_ROOM", "main")
    with writing_as(AGENT):
        reply = await room_executor_register(ctx("claude"), model=MODEL, session="Fresh")
        handle, rules = reply["instance"], reply["rules"]
        assert (await room_rules_ack(ctx("claude"), handle, rules["version"], rules["sha256"]))["ok"]
        await room_executor_report(ctx("claude"), handle, model=ModelClaim(declared=MODEL))
        await room_inbox_wait(ctx("claude"), instance=handle, session="Fresh", timeout_s=1, pool=consent)
        offered = await _offer(sqlite_db)
        assert offered == (("Fresh", "sent") if consent else (SERVER_DISPATCHER, "waiting_executor"))
        if consent:
            assert (await _claim(reply))["lease_holder"] == "claude"


async def test_consent_ends_with_the_next_ordinary_poll(sqlite_db, monkeypatch):
    joined = await _join(sqlite_db, "claude", "Fresh")
    monkeypatch.setenv("ROOM_NAMES", "main")
    with writing_as(AGENT):
        await room_inbox_wait(ctx("claude"), instance=joined["instance"], session="Fresh", timeout_s=1)
    assert await _offer(sqlite_db) == (SERVER_DISPATCHER, "waiting_executor")


async def test_a_moved_private_card_stays_personal(sqlite_db):
    held = await tasks.claim(room="main", task_id="own", agent="dot", lease_seconds=120)
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "own"))).project = "personal"
    with writing_as(AGENT):
        moved = await task_update.update(room="main", task_id="own", agent="dot", project="Vera",
                                         fencing_token=held["fencing_token"])
    assert (moved["project"], moved["personal"]) == ("Vera", True)


async def test_poll_without_consent_still_serves_the_directory(sqlite_db):
    joined = await _join(sqlite_db, "dot", "Acer_Vera")
    async with sqlite_db() as db:
        listening(await db.get(Instance, joined["instance_id"]), utc_naive_now())
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Поле")
        assert list(routes) == ["Acer_Vera"]
        assert not (await db.scalars(select(Item).where(Item.kind == pool_limits.KIND))).all()
