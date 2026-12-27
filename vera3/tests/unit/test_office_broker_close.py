"""Незакрытый прогон брокера: карточку никто не берёт в обход, закрыть его может только владелец,
текст карточки лежит в журнале один раз и наружу выходит замаскированным."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_dashboard_task_owner_flow import owner_client
from test_office_broker_publication import (  # noqa: F401
    PRINCIPAL,
    _completed,
    _running,
    _task,
    env,
    opened,
)
from test_office_broker_recovery import (
    _crash,
    _edit,
    _next_executor,
    _offer_to_new,
    _reopen,
)
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_close import close_run_by_owner
from vera_shared.office.executors.broker_marks import has_live_mark, unresolved
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import task_queue, tasks
from vera_shared.room.source_kind import AGENT, writing_as

pytestmark = pytest.mark.asyncio
SECRET = "ghp_" + "CANARY" * 4
CLOSE = "/tasks/main/t1/broker-run/close"


async def _claim(agent: str = "claude") -> dict:
    return await tasks.claim(room="main", task_id="t1", agent=agent, lease_seconds=600)


async def _marks(db) -> list[dict]:
    async with db() as s:
        rows = await s.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.task_id == "t1", RoomTaskEventRow.kind == "progress"
        ).order_by(RoomTaskEventRow.id))
        return [data["broker_run"] for data in rows if data and "broker_run" in data]


async def _open_by_both_rules(db) -> tuple[bool, bool]:
    async with db() as s:
        listed = await s.scalar(select(RoomTaskRow.task_id).where(
            RoomTaskRow.task_id == "t1", has_live_mark()))
        return await unresolved(s, "main", "t1"), listed is not None


async def _left_running(db) -> tuple:
    """Процесс умер, прогон 101 остался, карточка снова свободна."""
    _, broker = await _running(db)
    await _crash(db)
    await _reopen(db)
    return broker, (await _task(db)).fencing_token


async def _next(agent: str) -> dict | None:
    return await task_queue.next_task(room="main", agent=agent, project=None, lease_seconds=600,
                                      session=None, account=None)


async def test_card_with_a_live_run_is_not_claimed_around_the_broker(
        sqlite_db, env) -> None:  # noqa: F811
    from vera_shared.inbox.delivery import delivery_safety
    from vera_shared.room.claim_gate import check_new_lease
    from vera_shared.timeutil import utc_naive_now

    await _left_running(sqlite_db)
    with pytest.raises(tasks.TaskBusy, match="unfinished broker run 101.*owner checks it"):
        await _claim()
    assert await _next("codex") is None
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        for agent in ("vera", "codex", PRINCIPAL):  # vera — доставка с дашборда
            got = await check_new_lease(s, row, utc_naive_now(), agent=agent, via="next")
            assert got is not None and got.code == "broker_run_open"
    assert delivery_safety.check_new_lease is check_new_lease
    assert (await _task(sqlite_db)).lease_holder is None


async def test_card_with_a_live_run_is_not_offered_to_another_agent(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from vera_shared.room import claim_gate, handoff

    async def before_the_gate(*_) -> None:  # захват, сделанный до появления этой проверки
        return None

    await _left_running(sqlite_db)
    with monkeypatch.context() as patched:
        patched.setattr(claim_gate, "open_mark", before_the_gate)
        token = (await _claim())["fencing_token"]
    with pytest.raises(handoff.HandoffError, match="unfinished broker run 101"):
        await handoff.offer(room="main", task_id="t1", agent="claude", fencing_token=token,
                            to_agent="codex")
    assert (await _task(sqlite_db)).pending_handoff_to is None


async def test_open_runs_are_listed_until_they_are_closed(sqlite_db, env) -> None:  # noqa: F811
    from vera_shared.office.executors.broker_marks_cli import open_runs

    _, token = await _left_running(sqlite_db)
    assert await open_runs() == [f"main/t1 [open]: broker run 101, started, {PRINCIPAL}"]
    await close_run_by_owner(room="main", task_id="t1", reason="сверено", run_ended=True,
                             expected_fencing_token=token)
    assert await open_runs() == []


async def test_submission_without_a_run_number_is_closed_by_its_key(
        sqlite_db, env) -> None:  # noqa: F811
    from test_office_broker_executor import FakeBroker, _offered, _ready
    from vera_shared.office.executors.broker_check import CHECK_MAX

    broker = FakeBroker()
    broker.lose_answer = True
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    run = ex.runs[("main", "t1")]  # Брокер молчит дольше срока сверки
    run.unclear_since, run.next_check = run.unclear_since - CHECK_MAX, None
    broker.refuse_submit = "unavailable"
    await ex.pump()
    task = await _task(sqlite_db)
    assert task.status == "blocked" and "submission office:main:t1:1 for 75 minutes" in task.note
    assert "the owner closes the run on the card page" in task.note
    with pytest.raises(tasks.TaskBusy, match="прогон с ключом office:main:t1:1 не закончен"):
        await close_run_by_owner(room="main", task_id="t1", reason="сверено",
                                 expected_fencing_token=task.fencing_token)
    async with owner_client() as c:
        assert 'name="run_ended"' in (await c.get("/office/hourly/detail/main/t1")).text
    closed = await close_run_by_owner(room="main", task_id="t1", reason="сверено", run_ended=True,
                                      expected_fencing_token=task.fencing_token)
    assert closed["changed"] and await _open_by_both_rules(sqlite_db) == (False, False)


async def test_owner_closes_the_run_and_the_card_can_be_claimed(sqlite_db, env) -> None:  # noqa: F811
    _, token = await _left_running(sqlite_db)
    form = {"reason": "у брокера прогона нет", "expected_fencing_token": str(token)}
    async with owner_client() as c:
        page = await c.get("/office/hourly/detail/main/t1")
        assert CLOSE in page.text and "прогон 101" in page.text
        stale = await c.post(CLOSE, data={**form, "expected_fencing_token": str(token + 1)})
        assert stale.status_code == 409
        assert (await c.post(CLOSE, data={**form, "reason": " "})).status_code == 422
        assert 'name="run_ended"' in page.text
        unfinished = await c.post(CLOSE, data=form)  # конца прогона Офис не видел
        assert unfinished.status_code == 409 and "Отмените прогон у брокера" in unfinished.text
        assert await _open_by_both_rules(sqlite_db) == (True, True)
        form["run_ended"] = "on"
        for _ in range(2):  # повтор ничего не пишет
            assert (await c.post(CLOSE, data=form)).status_code == 200
        assert CLOSE not in (await c.get("/office/hourly/detail/main/t1")).text
    checked = [m for m in await _marks(sqlite_db) if m["state"] == "checked"]
    assert [(m["run_id"], m["was"]) for m in checked] == [(101, "started")]
    async with sqlite_db() as s:
        event = await s.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == "t1", RoomTaskEventRow.kind == "progress"
        ).order_by(RoomTaskEventRow.id.desc()).limit(1))
    assert (event.agent, event.source_kind, event.data["reason"], event.data["run_ended"]) == (
        "owner", "human", "у брокера прогона нет", True)
    assert await _open_by_both_rules(sqlite_db) == (False, False)
    assert (await _claim())["lease_holder"] == "claude"


async def test_closed_run_lets_the_broker_start_a_new_one(sqlite_db, env) -> None:  # noqa: F811
    broker, token = await _left_running(sqlite_db)
    broker.events_refusal = "unavailable"  # события прежнего прогона уже не прочесть
    await close_run_by_owner(room="main", task_id="t1", reason="сверено", run_ended=True,
                             expected_fencing_token=token)
    ex = await _offer_to_new(sqlite_db, broker)
    assert len(broker.submitted) == 2 and ex.runs[("main", "t1")].run_id == 102


async def test_same_instance_gets_a_free_card_again_after_closing(
        sqlite_db, env) -> None:  # noqa: F811
    from office_e4_synthetic import router
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.office.dispatch import live

    ex, broker = await _running(sqlite_db)
    ex.runs.clear()  # исполнитель жив, но прогон потерял
    await _reopen(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).values(status="ready"))
        await s.commit()
    ex._claim_at = 0.0
    await ex.tick()  # заявка была пустой, пока шёл прогон: без новой карточку не предложат
    assert ex._claimed == frozenset({"office"})
    await close_run_by_owner(room="main", task_id="t1", reason="сверено", run_ended=True,
                             expected_fencing_token=(await _task(sqlite_db)).fencing_token)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    assert len(broker.submitted) == 2


async def test_agents_cannot_close_a_run(sqlite_db, env) -> None:  # noqa: F811
    from dashboard.console.pult_operations import OPERATIONS

    _, token = await _left_running(sqlite_db)
    args = {"room": "main", "task_id": "t1", "reason": "r", "expected_fencing_token": token}
    with writing_as(AGENT), pytest.raises(tasks.TaskBusy, match="only the owner"):
        await close_run_by_owner(**args)
    bridge = VIA_MCP.set(True)
    try:
        with pytest.raises(tasks.TaskBusy, match="only the owner"):
            await close_run_by_owner(**args)
    finally:
        VIA_MCP.reset(bridge)
    assert "broker-run" not in str(OPERATIONS)
    assert await _open_by_both_rules(sqlite_db) == (True, True)


async def test_run_under_a_live_lease_is_not_closed(sqlite_db, env) -> None:  # noqa: F811
    await _running(sqlite_db)
    with pytest.raises(tasks.TaskBusy, match="is held by"):
        await close_run_by_owner(room="main", task_id="t1", reason="r",
                                 expected_fencing_token=(await _task(sqlite_db)).fencing_token)


async def test_settled_run_without_a_release_stays_open_in_both_rules(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    from vera_shared.office.executors import broker_runs

    async def dies(*_, **__) -> None:
        raise RuntimeError("process died")

    ex, broker = await _completed(sqlite_db)
    with monkeypatch.context() as patched:
        patched.setattr(broker_runs, "release_run", dies)
        await ex.pump()
    assert (await _marks(sqlite_db))[-1]["state"] == "settled"
    assert await _open_by_both_rules(sqlite_db) == (True, True)
    await _next_executor(sqlite_db, broker)
    assert len(broker.submitted) == 1
    assert await _open_by_both_rules(sqlite_db) == (False, False)


async def test_card_text_is_stored_once_and_never_leaves_unmasked(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import open_task, router
    from test_office_broker_executor import FakeBroker, _ready
    from vera_mcp import room_tools
    from vera_shared.office.dispatch import live

    monkeypatch.setenv("ROOM_NAMES", "main")
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await _edit(sqlite_db, title=f"token {SECRET}", next_action=f"token {SECRET}",
                note=f"token {SECRET}")
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    marks = await _marks(sqlite_db)
    assert [(m["state"], "card" in m) for m in marks] == [("submitting", True), ("started", False)]
    assert SECRET in str(marks[0]) and marks[0]["card_sha"] == marks[1]["card_sha"]
    events = (await room_tools.room_task_history("t1"))["events"]
    assert "broker_run" in str(events) and "CANARY" not in str(events)


async def test_expired_lease_does_not_open_the_card_while_the_run_lives(
        sqlite_db, env) -> None:  # noqa: F811
    await _running(sqlite_db)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        row.lease_until -= timedelta(hours=2)
        await s.commit()
    with pytest.raises(tasks.TaskBusy, match="broker run 101"):
        await _claim("codex")
