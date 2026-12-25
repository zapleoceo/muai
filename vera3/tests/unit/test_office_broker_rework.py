"""Доработка после проверки: сданную карточку исполнитель берёт снова один раз и только по явному возврату."""
from __future__ import annotations

import logging

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import func, select, update
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    _ready,
    env,
)
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors import broker_queue
from vera_shared.office.executors.broker_returns import (
    OVER_LIMIT,
    REWORK_LIMIT,
    SUBMITTED,
    pickup_returns,
)
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

SHA = "a" * 40
PR = "https://github.com/zapleoceo/muai/pull/833"
QA = {"repo": "muai", "pr": 833, "sha": SHA}
REVIEW = "Нет теста на пустой список"
SUBMIT = ("qa_submitted", "claude-duet", QA)
REJECT = ("qa_rejected", "office-qa", {**QA, "review": REVIEW})
PASS = ("qa_passed", "office-qa", {**QA, "review": "Принято"})
TAKE = ("claimed", "claude-duet", None)
FREE = ("released", "claude-duet", {"status": "open"})
BACK = (*FREE, "Возврат в очередь на доработку #833. Что исправить: пустой список")


@pytest.fixture(autouse=True)
def fresh_lines(monkeypatch):
    monkeypatch.setattr(broker_queue, "_SAID", {})


async def _write(db, *events: tuple) -> None:
    """События одной аренды: (вид, агент, данные[, текст])."""
    async with db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.fencing_token += 1
        for kind, agent, data, *text in events:
            await record_event(s, room="main", task_id="t1", kind=kind, agent=agent, data=data,
                               fencing_token=task.fencing_token, text=text[0] if text else None)
        await s.commit()


async def _hand_in(db, agent: str = PRINCIPAL) -> None:
    """Серверный исполнитель сдал ветку, карточка снова свободна."""
    mark = {"broker_run": {"state": "settled", "key": "k",
                           "handed": {"branch": "office/t1", "sha": SHA, "pr": PR}}}
    await _write(db, ("claimed", agent, {"via": "next"}), ("progress", agent, mark),
                 ("released", agent, {"status": "blocked"}))


async def _past(db):
    async with db() as s:
        return await pickup_returns(s, "main", "t1")


async def _submitted_card(db) -> tuple:
    broker = FakeBroker()
    ex = await _ready(db, broker)
    await open_task(db, "t1")
    await _hand_in(db)
    return ex, broker


async def _runs(ex, broker) -> int:
    """Сколько прогонов даёт карточка: каждый кончается сдачей ветки, и карточку снова открывают."""
    from vera_shared.db.engine import get_session

    for _ in range(4):
        await ex.tick()
        for run in list(ex.runs.values()):
            broker.emit(run.run_id, "run.completed")
        await ex.tick()
        async with get_session() as s:
            await s.execute(update(RoomTaskRow).values(status="open"))
            await s.commit()
    return len(broker.submitted)


async def test_submitted_card_is_not_taken_again(sqlite_db, pickup) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    assert await _runs(ex, broker) == 0
    assert broker_queue._SAID[(PRINCIPAL, "main", "t1")] == SUBMITTED


@pytest.mark.parametrize("events", [
    pytest.param((TAKE, SUBMIT, REJECT, FREE), id="qa-rejected"),
    pytest.param((TAKE, BACK), id="explicit-return"),
    pytest.param((TAKE, SUBMIT, REJECT, BACK), id="rejected-and-returned"),
    pytest.param((TAKE, SUBMIT, PASS, BACK), id="returned-after-acceptance"),
    pytest.param((TAKE, SUBMIT, REJECT, ("released", "claude-duet", {"status": "open", "executor_quota": True})),
                 id="rejected-then-quota"),
])
async def test_rework_gives_exactly_one_run_with_the_remarks(sqlite_db, pickup, events) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, *events)
    assert await _runs(ex, broker) == 1
    prompt = broker.submitted[0].prompt
    assert "доработка №1" in prompt and all(part in prompt for part in (PR, "office/t1", SHA))
    assert (REVIEW in prompt) == (REJECT in events) and (BACK[3] in prompt) == (BACK in events)


STEP = {"before": {"next_action": "старый шаг"}, "after": {"next_action": "дождаться выпуска"}}


@pytest.mark.parametrize("events", [
    pytest.param((TAKE, SUBMIT, PASS, FREE), id="accepted"),
    pytest.param((TAKE, SUBMIT, PASS, FREE, ("metadata_updated", "dot", STEP)), id="accepted-new-step"),
    pytest.param((TAKE, SUBMIT, REJECT, SUBMIT, PASS, FREE), id="fixed-and-accepted"),
    pytest.param((TAKE, SUBMIT, REJECT, SUBMIT, FREE), id="fixed-and-in-review"),
    pytest.param((TAKE, SUBMIT, ("qa_rejected", "office-qa", QA), FREE), id="technical-refusal"),
    pytest.param((TAKE, ("released", "claude-duet", {"status": "open", "executor_quota": True}, BACK[3])),
                 id="quota"),
    pytest.param((TAKE, (*FREE, "Лимит подписки, работа не начиналась")), id="plain-release"),
    pytest.param((("metadata_updated", "dot", STEP),), id="new-step"),
    pytest.param((("claimed", PRINCIPAL, None), ("released", PRINCIPAL, {"status": "open"}, BACK[3])), id="own"),
    pytest.param((("released", "broker-codex", {"status": "open"}, BACK[3]),), id="other-broker"),
    pytest.param((("released", "watchdog", {"status": "open"}, BACK[3]),
                  ("lease_expired", "watchdog", None)), id="watchdog"),
])
async def test_anything_else_gives_no_run(sqlite_db, pickup, events) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, *events)
    assert await _runs(ex, broker) == 0


@pytest.mark.parametrize("held", [
    {"recovery_hold": True}, {"auto_pickup": False}, {"pending_handoff_to": "dot"},
    {"waiting_decision_owner": "owner", "waiting_reason": "ждёт решения"}, {"personal": True},
    {"lease_holder": "claude", "lease_until": "later"}, {"waiting_until": "later"},
    {"depends_on": ["missing"]},
])
async def test_rework_lifts_only_the_review_ban(sqlite_db, pickup, held) -> None:  # noqa: F811
    from datetime import timedelta

    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, TAKE, SUBMIT, REJECT, FREE)
    later = utc_naive_now() + timedelta(hours=1)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(
            {key: later if value == "later" else value for key, value in held.items()}))
        await s.commit()
    await ex.tick()
    assert not broker.submitted


async def test_temporary_return_keeps_the_rework_after_a_pause(sqlite_db, pickup) -> None:  # noqa: F811
    from datetime import timedelta

    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, TAKE, SUBMIT, REJECT, FREE)
    broker.refuse_submit = "busy"
    await ex.tick()
    broker.refuse_submit = None
    await ex.tick()
    past = await _past(sqlite_db)
    assert not broker.submitted and past.rework
    assert past.refusal(PRINCIPAL, utc_naive_now()).startswith("пауза")
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskEventRow).values(at=utc_naive_now() - timedelta(minutes=2)))
        await s.commit()
    await ex.tick()
    assert len(broker.submitted) == 1 and REVIEW in broker.submitted[0].prompt


async def test_refused_work_of_another_agent_comes_with_the_remarks(sqlite_db, pickup) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await _write(sqlite_db, TAKE, SUBMIT, REJECT, FREE)
    assert await _runs(ex, broker) == 1 and REVIEW in broker.submitted[0].prompt


async def test_a_person_does_not_cancel_the_remarks(sqlite_db, pickup) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, TAKE, SUBMIT, REJECT, FREE)
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="unblocked", source_kind=HUMAN)
        await s.commit()
    assert await _runs(ex, broker) == 1


async def test_limit_counts_the_card_and_not_the_executor(sqlite_db, pickup) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    for agent in ("broker-codex", PRINCIPAL, "broker-codex")[:REWORK_LIMIT]:
        await _write(sqlite_db, TAKE, SUBMIT, REJECT, FREE)
        assert not (await _past(sqlite_db)).barred
        await _hand_in(sqlite_db, agent)
        assert (await _past(sqlite_db)).barred == {PRINCIPAL, "broker-codex"}
    await _write(sqlite_db, TAKE, SUBMIT, REJECT, FREE)
    await ex.tick()
    await ex.tick()
    past = await _past(sqlite_db)
    assert not broker.submitted and past.reworks == REWORK_LIMIT + 1
    assert past.refusal("broker-codex", utc_naive_now()) == OVER_LIMIT
    async with sqlite_db() as s:
        told = list(await s.execute(select(RoomMessageRow.to_agent, RoomMessageRow.body).where(
            RoomMessageRow.message_id == f"broker-reworks:main:t1:{REWORK_LIMIT + 1}")))
    assert len(told) == 1 and told[0].to_agent == "dot"
    assert REVIEW in told[0].body and PR in told[0].body


async def test_reason_is_one_line_without_messages(sqlite_db, pickup, caplog) -> None:  # noqa: F811
    ex, _ = await _submitted_card(sqlite_db)
    await _write(sqlite_db, TAKE, SUBMIT, PASS, FREE)
    async with sqlite_db() as s:
        before = await s.scalar(select(func.count()).select_from(RoomMessageRow))
    with caplog.at_level(logging.INFO, logger=broker_queue.log.name):
        await ex.tick()
        await ex.tick()
    lines = [r.getMessage() for r in caplog.records if r.name == broker_queue.log.name]
    assert lines == [f"{PRINCIPAL} не берёт карточку t1: {broker_queue.IN_REVIEW}"]
    async with sqlite_db() as s:
        assert await s.scalar(select(func.count()).select_from(RoomMessageRow)) == before


async def test_handed_branch_is_read_from_an_older_release_note(sqlite_db, pickup) -> None:  # noqa: F811
    await open_task(sqlite_db, "t1")
    await _write(sqlite_db, ("claimed", PRINCIPAL, {"via": "next"}),
                 ("released", PRINCIPAL, {"status": "blocked"},
                  f"PR {PR}, ветка office/t1-2, SHA {SHA}. Запрос на выпуск получит claude-duet — checkpoint"))
    handed = (await _past(sqlite_db)).handed
    assert (handed.pr, handed.branch, handed.sha) == (PR, "office/t1-2", SHA)
    await _write(sqlite_db, TAKE, ("qa_submitted", "claude-duet", {**QA, "sha": "b" * 40}))
    handed = (await _past(sqlite_db)).handed
    assert (handed.pr, handed.branch, handed.sha) == (PR, "office/t1-2", "b" * 40)


async def test_real_qa_refusal_and_release_give_one_run(sqlite_db, pickup) -> None:  # noqa: F811
    """Те же события пишут сами функции комнаты: захват, сдача в ОТК, отказ, освобождение."""
    from vera_shared.room import qa, task_lifecycle

    ex, broker = await _submitted_card(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(status="blocked"))
        await record_event(s, room="main", task_id="t1", kind="qa_required", agent="office-pm")
        await s.commit()
    card = {"room": "main", "task_id": "t1"}
    held = await task_lifecycle.claim(**card, agent="claude-duet", lease_seconds=900)
    lease = {**card, "agent": "claude-duet", "fencing_token": held["fencing_token"]}
    sent = await qa.submit(**lease, repo="muai", pr=833, sha=SHA)
    started, _, _ = await qa.start("main", "t1", sent["revision"], 1, "c" * 40, "d" * 40)
    await qa.finish("main", "t1", started, False, REVIEW)
    await task_lifecycle.release(**lease, status="open")
    assert await _runs(ex, broker) == 1 and REVIEW in broker.submitted[0].prompt
