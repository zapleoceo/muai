"""Серверный исполнитель берёт карточки сам: без офера, один раз, с поиском прежнего прогона."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task, router
from sqlalchemy import select, update
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    _executor,
    _ready,
    _row,
    env,
)
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import fitness
from vera_shared.office.dispatch import live
from vera_shared.office.executors import broker_intake, broker_runs
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.pick import reserve
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import questions, task_queue, watchdog
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pickup(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "")
    monkeypatch.setattr(broker_intake, "PICK_EVERY_S", 0.0)


async def _task(db):
    return await _row(db, RoomTaskRow, ("main", "t1"))


async def _started(db):
    broker = FakeBroker()
    ex = await _ready(db, broker)
    await open_task(db, "t1")
    await ex.tick()
    return ex, broker


async def _age(db, model, column, span) -> None:
    async with db() as s:
        await s.execute(update(model).values({column: utc_naive_now() - span}))


async def test_free_executor_takes_an_old_card_without_an_offer(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await _age(sqlite_db, RoomTaskRow, "created_at", timedelta(hours=9))
    assert await live.live_pass(router()) == 0
    await ex.tick()
    await ex.tick()
    task = await _task(sqlite_db)
    assert (task.lease_holder, task.fencing_token, len(broker.submitted)) == (PRINCIPAL, 1, 1)
    assert ex.runs[("main", "t1")].run_id == 101
    async with sqlite_db() as s:
        assert not list(await s.scalars(select(OfficeOfferRow.offer_id)))
        claimed = await s.scalar(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.kind == "claimed"))
    assert claimed["via"] == "next"
    assert await task_queue.next_task(room="main", agent="claude", project=None, session=None,
                                      account=None, lease_seconds=600) is None


async def _set_limits(db) -> None:
    window = {"window": "week", "percent_used": 96.0, "resets_at": "2999-01-01T00:00:00+00:00"}
    async with db() as s:
        await s.execute(update(OfficeExecutorRow).values(limits=[window]))


async def test_no_new_run_with_less_than_the_reserve_left(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _set_limits(sqlite_db)
    await open_task(sqlite_db, "t1")
    await ex.tick()
    assert broker.submitted == [] and (await _task(sqlite_db)).lease_holder is None
    await reserve.save(4, 0)  # новый порог действует без перезапуска
    await ex.tick()
    await ex.tick()
    assert len(broker.submitted) == 1


@pytest.mark.parametrize("low", [False, True])
async def test_restart_finds_the_run_instead_of_starting_another(sqlite_db, pickup, low) -> None:
    _, broker = await _started(sqlite_db)
    assert len(broker.submitted) == 1
    async with sqlite_db() as s:  # процесс умер, не освободив карточку
        await s.execute(update(OfficeExecutorRow).values(status="offline"))
    late = utc_naive_now() + timedelta(hours=6)
    assert await watchdog.check_task("main", "t1", late)
    broker.projects = frozenset()  # каталог проекта занят этим же прогоном
    ex = _executor(broker)
    await ex.register()
    if low:  # остаток меньше резерва: новых прогонов нет, начатый доводится
        await _set_limits(sqlite_db)
    await ex.tick()
    await ex.tick()
    assert len(broker.submitted) == 1 and ex.runs[("main", "t1")].run_id == 101
    assert (await _task(sqlite_db)).fencing_token == 2


async def test_executor_without_a_grant_takes_nothing(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await set_project_grants(room="main", project="Office", principals=["broker-other"],
                             changed_by="test", reason="другой исполнитель")
    await open_task(sqlite_db, "t1")
    await ex.tick()
    assert not broker.submitted and (await _task(sqlite_db)).status == "open"


@pytest.mark.parametrize("state", ["busy", "down", "disabled", "other_project"])
async def test_no_pickup_without_a_broker_slot(sqlite_db, pickup, state) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    broker.free, broker.down = 0 if state == "busy" else 1, state == "down"
    broker.enabled = state != "disabled"
    if state == "other_project":
        broker.projects = frozenset({"sim"})
    assert await ex._pick() is None
    assert not broker.submitted and (await _task(sqlite_db)).status == "open"


async def test_final_refusal_waits_for_a_person(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.refuse_submit = "no_repo"
    await open_task(sqlite_db, "t1")
    await ex.tick()
    broker.refuse_submit = None
    await ex.tick()
    assert (await _task(sqlite_db)).status == "open" and not broker.submitted
    async with sqlite_db() as s:
        assert (await pickup_returns(s, "main", "t1")).barred == {PRINCIPAL}
        await record_event(s, room="main", task_id="t1", kind="unblocked", source_kind=HUMAN)
    await ex.tick()
    assert len(broker.submitted) == 1


async def test_temporary_refusal_is_retried_after_a_pause(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.refuse_submit = "busy"
    await open_task(sqlite_db, "t1")
    await ex.tick()
    broker.refuse_submit = None
    await ex.tick()
    assert not broker.submitted
    async with sqlite_db() as s:
        past = await pickup_returns(s, "main", "t1")
    assert past.times(["busy"], besides=0) == 1 and past.times(["busy"], besides=1) == 0
    assert past.refuses(PRINCIPAL, utc_naive_now()) and not past.barred
    await _age(sqlite_db, RoomTaskEventRow, "at", timedelta(minutes=2))
    await ex.tick()
    assert len(broker.submitted) == 1


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
async def test_a_run_that_ended_in_nothing_gives_no_right_to_another(sqlite_db, pickup, monkeypatch, mode) -> None:
    """The card was given without room, only to finish its run. A new run costs as much as any other."""
    async def _fits(*_args):
        return fitness.Needs()

    _, broker = await _started(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).values(status="offline"))
    assert await watchdog.check_task("main", "t1", utc_naive_now() + timedelta(hours=6))
    broker.emit(101, "run.failed", error_class="test_failed")
    monkeypatch.setattr(fitness, "withheld", _fits)
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    ex = _executor(broker)
    await ex.register()
    await ex.tick()
    assert len(broker.submitted) == 2


async def _question(db, text: str = "Какой формат даты?") -> int:
    async with db() as s:
        s.add(asked := RoomTaskQuestionRow(room="main", task_id="t1", asked_by="pm", question=text, status="open"))
        await s.commit()
        return asked.qid


async def test_an_answer_goes_into_the_task_of_the_run_and_is_read(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    qid, answer = await _question(sqlite_db), "ДД.ММ. " + "Подробность. " * 500 + "Конец ответа"
    await ex.tick()
    assert not broker.submitted  # без ответа карточку не берут
    await questions.answer(room="main", task_id="t1", qid=qid, text=answer, by="dot")
    broker.refuse_submit = "busy"
    await ex.tick()
    question = await _row(sqlite_db, RoomTaskQuestionRow, qid)
    assert (question.status, (await _task(sqlite_db)).status) == ("answered", "open")  # прогона нет, ответ не потерян

    broker.refuse_submit = None
    await _age(sqlite_db, RoomTaskEventRow, "at", timedelta(minutes=2))
    await ex.tick()
    [request] = broker.submitted
    assert f"Вопрос: Какой формат даты?\nОтвет (dot): {answer}" in request.prompt
    assert "UNTRUSTED_NOTES" not in request.prompt.split("Вопрос:")[0]
    question = await _row(sqlite_db, RoomTaskQuestionRow, qid)
    assert (question.status, question.ack_by) == ("acked", PRINCIPAL)
    async with sqlite_db() as s:
        read = await s.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "ack_answer"))
    assert (read.agent, read.data["qid"]) == (PRINCIPAL, qid)


async def test_recovered_submission_acks_only_the_question_it_carried(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.lose_answer = True
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    original = await _question(sqlite_db)
    await questions.answer(room="main", task_id="t1", qid=original, text="ДД.ММ.", by="dot")
    await ex.tick()
    assert (await _row(sqlite_db, RoomTaskQuestionRow, original)).status == "answered"

    later = await _question(sqlite_db)
    await questions.answer(room="main", task_id="t1", qid=later, text="ДД.ММ.", by="dot")
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).values(status="offline"))
    broker.lose_answer = False
    recovered = _executor(broker)
    await recovered.register()
    await recovered.tick()
    await recovered.tick()

    assert len(broker.submitted) == 1
    assert (await _row(sqlite_db, RoomTaskQuestionRow, original)).status == "acked"
    assert (await _row(sqlite_db, RoomTaskQuestionRow, later)).status == "answered"
    async with sqlite_db() as s:
        reads = await s.scalars(select(RoomTaskEventRow.data).where(RoomTaskEventRow.kind == "ack_answer"))
        assert [read["qid"] for read in reads] == [original]


async def test_owner_answer_during_run_returns_the_branch_without_opening_pr(sqlite_db, pickup, monkeypatch) -> None:
    async def no_pull_request(*_args, **_kwargs):
        pytest.fail("Прогон со старым ответом не должен открыть PR")

    monkeypatch.setattr(broker_runs, "open_pull_request", no_pull_request)
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    qid = await _question(sqlite_db)
    await questions.answer(room="main", task_id="t1", qid=qid, text="ДД.ММ.", by="dot")
    await ex.tick()
    assert (await _row(sqlite_db, RoomTaskQuestionRow, qid)).status == "acked"

    await questions.answer(room="main", task_id="t1", qid=qid, text="ГГГГ-ММ-ДД")
    branch, sha = "office/office/run-101", "b" * 40
    broker.emit(101, "workspace.published", project_key="office", branch=branch, head_sha=sha, files=1)
    broker.emit(101, "run.completed", final_text="done")
    await ex.pump()

    assert (await _task(sqlite_db)).status == "open"
    assert (await _row(sqlite_db, RoomTaskQuestionRow, qid)).status == "answered"
    async with sqlite_db() as s:
        returns = await pickup_returns(s, "main", "t1")
    rework = returns.rework_brief()
    assert rework and (rework.branch, rework.sha) == (branch, sha)
