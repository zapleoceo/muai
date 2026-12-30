"""PM asks the model family once, keeps real work and reuses the original delivery."""
from datetime import timedelta

import pytest
from dashboard import pm_presence as presence
from dashboard.console import overview
from dashboard.console.agents_screen import agents_screen
from sqlalchemy import select
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_executor_profiles
from vera_shared.office.pm_presence import KEY
from vera_shared.room import tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.messages import add_message
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MIN = timedelta(minutes=1)
SESSION = "Acer_Example"
TERRA = "gpt-6.1-terra"


async def _held(factory, model=TERRA, seconds=600, **extra):
    client = await register_instance(principal="codex", session=SESSION,
                                     client_info={"executor_model": model, **extra})
    key = {"room": "main", "task_id": "pm-work"}
    await tasks.open_task(**key, title="work", paths=None, project="Vera", agent="office_dashboard",
                          auto_pickup=True, responsible=SESSION)
    await tasks.claim(**key, agent="codex", session=SESSION, instance=client["instance"], lease_seconds=seconds)
    async with factory() as db:
        db.add(Item(kind="office_pm", id="pm-work", body={"trusted": True, "project": "Vera",
                   "models": ["terra", "sonnet"], "access_required": True}))
    return client["instance_id"], utc_naive_now()


async def _reply(factory, manager, command):
    async with factory() as db:
        request = await db.scalar(select(Message).where(Message.status == "request"))
        assert request.to_agent in ("dot", "claude-duet") and SESSION in request.body
        await add_message(db, room="main", message_id="reply-" + manager, from_agent=manager,
                          to_agent="watchdog", in_reply_to=request.message_id, body=command)


@pytest.mark.parametrize(("model", "manager"), [(TERRA, "dot"), ("claude-sonnet-5-5", "claude-duet")])
async def test_manager_confirms_archive_once(sqlite_db, model, manager):
    ident, now = await _held(sqlite_db, model)
    assert not await presence.check_presence(now + 14 * MIN)
    assert await presence.check_presence(now + 16 * MIN) == 1
    assert not await presence.check_presence(now + 17 * MIN)
    await _reply(sqlite_db, "other", "archived")
    await presence.check_presence(now + 18 * MIN)
    async with sqlite_db() as db:
        assert (await db.get(Task, ("main", "pm-work"))).lease_holder == "codex"
        assert (await db.get(Instance, ident)).client_info[KEY]["status"] == "waiting"
    await _reply(sqlite_db, manager, "archived")
    assert not await presence.check_presence(now + 19 * MIN)
    assert not await presence.check_presence(now + 20 * MIN)
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", "pm-work"))
        assert task.status == "open" and not task.lease_holder and task.auto_pickup
        assert task.fencing_token == 1
        client = await db.get(Instance, ident)
        assert client.client_info[KEY]["status"] == "archived"
        assert ident not in await pm_executor_profiles.profiles(db, now)
        assert (await db.scalars(select(Message.to_agent).where(Message.status == "request"))).all() == [manager]


async def test_manager_timeout_reversible_and_live_lease_kept(sqlite_db):
    ident, now = await _held(sqlite_db, seconds=3600)
    assert await presence.check_presence(now + 16 * MIN) == 1
    await presence.check_presence(now + 32 * MIN)
    async with sqlite_db() as db:
        client = await db.get(Instance, ident)
        assert client.client_info[KEY]["status"] == "offline"
        assert client.client_info[KEY]["reason"] == "timeout"
        assert (await db.get(Task, ("main", "pm-work"))).lease_holder == "codex"
        client.last_seen_at = now + 33 * MIN
        await db.flush()
        assert ident in await pm_executor_profiles.profiles(db, now + 33 * MIN)


async def test_real_signal_wins_over_stale_reply(sqlite_db):
    ident, now = await _held(sqlite_db)
    assert await presence.check_presence(now + 16 * MIN) == 1
    await _reply(sqlite_db, "dot", "unreachable")
    async with sqlite_db() as db:
        (await db.get(Instance, ident)).last_seen_at = now + 17 * MIN
    await presence.check_presence(now + 18 * MIN)
    async with sqlite_db() as db:
        assert (await db.get(Instance, ident)).client_info[KEY]["status"] == "returned"
        assert (await db.get(Task, ("main", "pm-work"))).lease_holder == "codex"


@pytest.mark.parametrize("reason", ["old", "unknown", "archived", "pause", "qa"])
async def test_no_ping_and_protected_work(sqlite_db, reason):
    ident, now = await _held(sqlite_db, "unrecognized" if reason == "unknown" else TERRA,
                             archived=reason == "archived")
    if reason == "pause":
        await snooze_by_owner(room="main", task_id="pm-work", reason="wait", span=MIN * 60)
    if reason == "qa":
        async with sqlite_db() as db:
            await record_event(db, room="main", task_id="pm-work", kind="review", agent="codex")
    assert not await presence.check_presence(now + (40 if reason == "old" else 16) * MIN)
    async with sqlite_db() as db:
        assert not await db.scalar(select(Message.id))
        task = await db.get(Task, ("main", "pm-work"))
        assert bool(task.lease_holder) == (reason not in {"old", "archived"})


@pytest.mark.parametrize("seconds", [600, 3600])
async def test_detached_holder_checkpoint_is_not_an_extension_of_its_lease(sqlite_db, seconds):
    _, now = await _held(sqlite_db, seconds=seconds, archived=True)
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "pm-work"))
        row.next_checkpoint_at = now + 90 * MIN

    await presence.check_presence(now + 16 * MIN)
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", "pm-work"))
        if seconds == 600:
            assert row.status == "open" and not row.lease_holder and row.auto_pickup
        else:
            assert row.status == "in_progress" and row.lease_holder == "codex"


async def test_fresh_bound_session_only_without_tasks(sqlite_db):
    client = await register_instance(principal="codex", session=SESSION,
                                     client_info={"executor_model": TERRA})
    async with sqlite_db() as db:
        db.add(Message(room="main", message_id="post", from_agent="codex", from_session=SESSION, body="hi"))
    assert any(p.confirmed for p in (await overview.overview()).executors if p.session == SESSION)
    assert (await overview.overview()).registrations[0].alive
    screen = await agents_screen()
    assert screen.counters.alive == 1
    session, = (s for account in screen.accounts for s in account.sessions)
    registration, = (await overview.overview()).registrations
    assert session.presence_until == registration.last_seen_at + 3 * MIN
    now = utc_naive_now()
    async with sqlite_db() as db:
        (await db.get(Instance, client["instance_id"])).last_seen_at = now - 2 * MIN
    assert (await agents_screen()).counters.alive == 1
    async with sqlite_db() as db:
        (await db.get(Instance, client["instance_id"])).last_seen_at = now - 3 * MIN
    assert not any(p.confirmed for p in (await overview.overview()).executors)
    assert not (await overview.overview()).registrations[0].alive
    assert not (await agents_screen()).counters.alive
    assert not await presence.check_presence(now + 16 * MIN)

@pytest.mark.parametrize("with_task", [True, False])
async def test_registered_developer_without_pm_task(sqlite_db, with_task):
    client = await register_instance(principal="codex", session=SESSION)
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(Reg(executor_id=client["instance_id"], epoch=1, principal="codex",
                   status="busy" if with_task else "enrolling", runtime="Room MCP", machine="acer",
                   model={"declared": TERRA}, last_seen_at=now))
    if with_task:
        await tasks.claim(room="main", task_id="regular", agent="codex", session=SESSION,
                          instance=client["instance"], lease_seconds=3600)
    assert await presence.check_presence(now + 16 * MIN) == 1
    assert not await presence.check_presence(now + 17 * MIN)
    async with sqlite_db() as db:
        request, = list(await db.scalars(select(Message)))
        assert request.to_agent == "dot" and request.task_id == ("regular" if with_task else None)
        assert request.status == ("request" if with_task else "question")
        await add_message(db, room="main", message_id="notice", from_agent="dot", to_agent="watchdog",
                          in_reply_to=request.message_id, body="archived")
    assert not await presence.check_presence(now + 18 * MIN)
    assert not await presence.check_presence(now + 70 * MIN)
    async with sqlite_db() as db:
        state = (await db.get(Instance, client["instance_id"])).client_info[KEY]
        assert state["status"] == "archived"
        if with_task:
            task = await db.get(Task, ("main", "regular"))
            assert task.status == "open" and not task.auto_pickup
        assert len(list(await db.scalars(select(Message)))) == 2
