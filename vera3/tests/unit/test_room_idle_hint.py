"""A silent Room listener receives a nudge, never an implicit lease or task content."""
import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError
from test_office_silent_listener import SESSION, _register
from test_room_passport_poll import ctx
from vera_mcp import room_inbox_wait as room_inbox_wait_module
from vera_mcp import room_wake
from vera_mcp.room_inbox_wait import room_inbox_wait
from vera_mcp.room_task_tools import room_task_next
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import messages, task_queue, visit
from vera_shared.room.free_cards import free_cards
from vera_shared.room.source_kind import AGENT, writing_as


@pytest.fixture(autouse=True)
def _slow_machine(monkeypatch):
    """The probe gives up after 1.5 seconds without a word. A busy CI runner may need longer."""
    real = asyncio.timeout
    monkeypatch.setattr(visit, "asyncio", SimpleNamespace(timeout=lambda _seconds: real(30)))


@pytest.mark.asyncio
async def test_wait_nudges_once_without_claim(sqlite_db, monkeypatch):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        args = {"instance": handle, "session": SESSION, "timeout_s": 1}
        async with sqlite_db() as db:
            db.add(RoomTaskRow(room="main", task_id="hidden-key", created_by="dot", title="private contents",
                               auto_pickup=True, project="Office", responsible="Server_Dispatcher"))
            await db.commit()
        result = await room_inbox_wait(ctx(), **args)
        assert result["next_step"] == "room_task_next" and result["work_hint"]
        assert not result["timed_out"] and not result["messages"]
        assert "private contents" not in str(result) and "hidden-key" not in str(result)
        async with sqlite_db() as db:
            assert not (await db.get(RoomTaskRow, ("main", "hidden-key"))).lease_holder
        assert (await room_inbox_wait(ctx(), **args))["timed_out"]
        claimed = await room_task_next(ctx(), instance=handle, session=SESSION)
        assert claimed["task"]["task_id"] == "hidden-key" and claimed["action"] == "claimed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["blocked", "busy", "wrong_session"])
async def test_no_false_wakeup(sqlite_db, monkeypatch, mode):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        async with sqlite_db() as db:
            db.add(RoomTaskRow(room="main", task_id="available", created_by="dot", project="Office",
                               auto_pickup=True, depends_on=["missing"] if mode == "blocked" else []))
            await db.commit()
        if mode == "busy":
            await room_task_next(ctx(), instance=handle, session=SESSION)
            async with sqlite_db() as db:
                db.add(RoomTaskRow(room="main", task_id="another", created_by="dot", project="Office",
                                   auto_pickup=True))
                await db.commit()
        session = SESSION if mode != "wrong_session" else "Other"
        result = await room_inbox_wait(ctx(), instance=handle, session=session, timeout_s=1)
        assert result["timed_out"] and "work_hint" not in result


async def _unread(sqlite_db, *, project, title="private contents"):
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="hidden-key", created_by="dot", title=title,
                           auto_pickup=True, project=project, responsible="Server_Dispatcher"))
        await db.commit()
    await messages.post_message(room="main", message_id="unread", from_agent="claude",
                                to_agent="dot", body="ping")


@pytest.mark.asyncio
async def test_unread_messages_do_not_hide_available_work(sqlite_db, monkeypatch):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await _unread(sqlite_db, project="Office")
        args = {"instance": handle, "session": SESSION, "timeout_s": 5}
        first = await room_inbox_wait(ctx(), **args)
        assert [m["body"] for m in first["messages"]] == ["ping"] and not first["timed_out"]
        assert first["next_step"] == "room_task_next" and first["work_hint"]
        assert "private contents" not in str(first) and "hidden-key" not in str(first)
        async with sqlite_db() as db:
            assert not (await db.get(RoomTaskRow, ("main", "hidden-key"))).lease_holder
        repeated = await room_inbox_wait(ctx(), **args)
        assert repeated["messages"] and "work_hint" not in repeated and "next_step" not in repeated


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["personal", "family"])
async def test_personal_work_gives_the_same_content_free_hint(sqlite_db, monkeypatch, project):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await _unread(sqlite_db, project=project)
        result = await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=5)
        assert result["messages"] and result["work_hint"] and result["next_step"] == "room_task_next"
        assert "private contents" not in str(result) and "hidden-key" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [{}, {"session": "Other"}, {"session": SESSION, "to": "claude"}])
async def test_messages_without_a_bound_listener_carry_no_hint(sqlite_db, monkeypatch, filters):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await _unread(sqlite_db, project="Office")
        result = await room_inbox_wait(ctx(), instance=handle, timeout_s=1, **filters)
        assert "work_hint" not in result


@pytest.mark.asyncio
async def test_failed_probe_still_delivers_messages(sqlite_db, monkeypatch):
    async def broken(**_kwargs):
        raise OperationalError("select", {}, Exception("synthetic"))

    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await _unread(sqlite_db, project="Office")
        monkeypatch.setattr(task_queue, "next_task", broken)
        result = await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=5)
        assert result["messages"] and "work_hint" not in result


def _card(task_id, **over):
    return RoomTaskRow(**{"room": "main", "task_id": task_id, "created_by": "dot", "project": "Office",
                          "auto_pickup": True} | over)


@pytest_asyncio.fixture
async def cards(sqlite_db):
    """Сигнал журнала карточек: читает свободные и ждёт конца чтения."""
    async def signal():
        room_wake._on_live(None, 0, "", "tasks")
        await room_wake._scan
    room_wake._bind_loop()
    await signal()
    return signal


async def _waits(waiter):
    """Ожидающий прошёл первую проверку и заснул."""
    async with asyncio.timeout(30):
        while not any(w.agent == "dot" for w in room_wake._waiters):
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.5)
    assert not waiter.done()


@pytest.mark.asyncio
async def test_a_new_free_card_is_noticed_at_once(sqlite_db, monkeypatch, cards):
    with writing_as(AGENT):
        args = {"instance": await _register(monkeypatch), "session": SESSION}
        assert (await room_inbox_wait(ctx(), **args, timeout_s=1))["timed_out"]   # проверка выдачи только что была
        waiter = asyncio.create_task(room_inbox_wait(ctx(), **args, timeout_s=80))
        await _waits(waiter)
        async with sqlite_db() as db:
            db.add(_card("fresh", title="private contents"))
        await cards()
        result = await asyncio.wait_for(waiter, 30)
        assert result["next_step"] == "room_task_next" and not result["timed_out"] and not result["messages"]
        assert "private contents" not in str(result) and "fresh" not in str(result)
        # та же карточка второй раз не будит
        assert (await room_inbox_wait(ctx(), **args, timeout_s=1))["timed_out"]


@pytest.mark.asyncio
async def test_a_card_that_appeared_between_two_waits_is_noticed(sqlite_db, monkeypatch, cards):
    with writing_as(AGENT):
        args = {"instance": await _register(monkeypatch), "session": SESSION}
        assert (await room_inbox_wait(ctx(), **args, timeout_s=1))["timed_out"]
        async with sqlite_db() as db:
            db.add(_card("between"))
        await cards()
        result = await asyncio.wait_for(room_inbox_wait(ctx(), **args, timeout_s=80), 30)
        assert result["next_step"] == "room_task_next"


@pytest.mark.asyncio
async def test_a_card_without_a_signal_is_found_by_the_recheck(sqlite_db, monkeypatch, cards):
    monkeypatch.setattr(room_inbox_wait_module, "RECHECK_S", 0.2)
    with writing_as(AGENT):
        args = {"instance": await _register(monkeypatch), "session": SESSION}
        waiter = asyncio.create_task(room_inbox_wait(ctx(), **args, timeout_s=80))
        await _waits(waiter)
        async with sqlite_db() as db:
            db.add(_card("quiet"))
        assert (await asyncio.wait_for(waiter, 30))["next_step"] == "room_task_next"


@pytest.mark.asyncio
async def test_a_card_becomes_free_when_its_dependency_is_done(sqlite_db, cards):
    async with sqlite_db() as db:
        db.add_all([_card("after", depends_on=["first"]), _card("first", auto_pickup=False),
                    _card("named", auto_pickup=False, responsible="Other"),
                    _card("held", pending_handoff_to="other"), _card("closed", status="done")])
    assert await free_cards("main") == {("named", "Other")}
    await cards()
    assert room_wake.version(SESSION) is None and room_wake.version("Other")
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "first"))).status = "done"
    await cards()
    assert room_wake.version(SESSION) and await free_cards("main") == {("named", "Other"), ("after", None)}


@pytest.mark.asyncio
async def test_progress_on_a_card_wakes_nobody(sqlite_db, cards):
    async with sqlite_db() as db:
        db.add(_card("old"))
    await cards()
    with room_wake.waiting("main", "dot", SESSION) as waiter:
        async with sqlite_db() as db:
            (await db.get(RoomTaskRow, ("main", "old"))).title = "changed"
        await cards()
        assert not waiter.event.is_set()


def test_cli_does_not_discard_server_hint(tmp_path):
    from test_room_poll import URL, Clock, _script, rp

    clock, calls = Clock(), []
    response = {"messages": [], "next_step": "room_task_next", "work_hint": "check"}
    code, result = rp.poll(URL, "t", 5, 60, instance="mine", rules_path=tmp_path / "unused",
                           call=_script([response], clock, calls), sleep=clock.sleep, clock=clock)
    assert code == rp.EXIT_OK and result == response and len(calls) == 1
