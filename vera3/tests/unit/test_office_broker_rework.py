"""Доработка после проверки: сданную карточку исполнитель берёт снова, когда её вернул другой агент."""
from __future__ import annotations

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import func, select
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    _ready,
    env,
)
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors import broker_pickup
from vera_shared.office.executors.broker_returns import (
    OVER_LIMIT,
    REWORK_LIMIT,
    SUBMITTED,
    pickup_returns,
)
from vera_shared.room.messages import already_posted
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

SHA = "a" * 40
PR = "https://github.com/zapleoceo/muai/pull/833"


@pytest.fixture(autouse=True)
def fresh_lines(monkeypatch):
    monkeypatch.setattr(broker_pickup, "_SAID", {})


async def _claims(db) -> int:
    async with db() as s:
        return await s.scalar(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "claimed", RoomTaskEventRow.agent == PRINCIPAL))


async def _write(db, *events: tuple[str, str, dict | None]) -> None:
    """Каждое событие — под новой арендой карточки, как у настоящего держателя."""
    async with db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.fencing_token += 1
        for kind, agent, data in events:
            await record_event(s, room="main", task_id="t1", kind=kind, agent=agent,
                               fencing_token=task.fencing_token, data=data)
        await s.commit()


async def _returned_by(db, agent: str) -> None:
    await _write(db, ("claimed", agent, None), ("released", agent, {"status": "open"}))


async def _handed_in(ex, db, broker: FakeBroker) -> None:
    """Сдача без временной причины: исполнитель отпустил карточку и больше её не берёт."""
    broker.refuse_submit = "no_repo"
    await open_task(db, "t1")
    await ex.tick()
    await ex.tick()
    assert await _claims(db) == 1


async def _past(db):
    async with db() as s:
        return await pickup_returns(s, "main", "t1")


async def test_returned_by_another_agent_is_taken_again(sqlite_db, pickup) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_in(ex, sqlite_db, broker)
    assert (await _past(sqlite_db)).refusal(PRINCIPAL, utc_naive_now()) == SUBMITTED
    await _returned_by(sqlite_db, "claude-duet")  # проверка дала BLOCK, карточка снова в очереди
    broker.refuse_submit = None
    await ex.tick()
    assert await _claims(sqlite_db) == 2 and len(broker.submitted) == 1
    assert "доработка №1" in broker.submitted[0].prompt


async def test_own_records_do_not_lift_the_bar(sqlite_db, pickup) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_in(ex, sqlite_db, broker)
    step = {"before": {"next_action": "старый шаг"}}
    await _returned_by(sqlite_db, PRINCIPAL)
    await _returned_by(sqlite_db, "broker-codex")
    await _returned_by(sqlite_db, "watchdog")
    await _write(sqlite_db, ("metadata_updated", PRINCIPAL, step),
                 ("metadata_updated", "watchdog", step))
    await ex.tick()
    assert await _claims(sqlite_db) == 1
    assert (await _past(sqlite_db)).barred == {PRINCIPAL}


async def test_a_new_step_from_the_coordinator_lifts_the_bar(sqlite_db, pickup) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_in(ex, sqlite_db, broker)
    same = {"before": {"next_action": "шаг"}, "after": {"next_action": "шаг"}}
    await _write(sqlite_db, ("metadata_updated", "dot", same))
    assert (await _past(sqlite_db)).barred == {PRINCIPAL}
    await _write(sqlite_db, ("metadata_updated", "dot", {"before": {"next_action": "шаг"}}))
    past = await _past(sqlite_db)
    assert not past.barred and past.reworks == {PRINCIPAL: 1}


async def test_rejection_of_the_handed_sha_lifts_the_bar(sqlite_db, pickup) -> None:  # noqa: F811
    await open_task(sqlite_db, "t1")
    settled = {"broker_run": {"state": "settled", "key": "k",
                              "handed": {"branch": "office/t1", "sha": SHA, "pr": PR}}}
    await _write(sqlite_db, ("claimed", PRINCIPAL, {"via": "next"}),
                 ("progress", PRINCIPAL, settled), ("released", PRINCIPAL, {"status": "blocked"}))
    past = await _past(sqlite_db)
    assert past.barred == {PRINCIPAL} and past.handed[PRINCIPAL].sha == SHA
    await _write(sqlite_db, ("qa_rejected", "office-qa", {"sha": "b" * 40}))
    assert (await _past(sqlite_db)).barred == {PRINCIPAL}
    await _write(sqlite_db, ("qa_rejected", "office-qa", {"sha": SHA}))
    past = await _past(sqlite_db)
    assert not past.barred and past.refusal(PRINCIPAL, utc_naive_now()) is None
    brief = past.rework_brief(PRINCIPAL)
    assert brief is not None and PR in brief and SHA in brief and "office/t1" in brief
    # временный возврат доработки — по-прежнему пауза, а не запрет
    await _write(sqlite_db, ("claimed", PRINCIPAL, {"via": "next"}),
                 ("watchdog_action", PRINCIPAL, {"action": "broker_returned", "code": "busy"}),
                 ("released", PRINCIPAL, {"status": "open"}))
    past = await _past(sqlite_db)
    assert not past.barred and past.refusal(PRINCIPAL, utc_naive_now()).startswith("пауза")


async def test_release_of_an_accepted_sha_is_not_a_rework(sqlite_db, pickup) -> None:  # noqa: F811
    await open_task(sqlite_db, "t1")
    settled = {"broker_run": {"state": "settled", "key": "k",
                              "handed": {"branch": "office/t1", "sha": SHA, "pr": PR}}}
    await _write(sqlite_db, ("claimed", PRINCIPAL, {"via": "next"}),
                 ("progress", PRINCIPAL, settled), ("released", PRINCIPAL, {"status": "blocked"}))
    await _write(sqlite_db, ("claimed", "claude-duet", None),
                 ("qa_passed", "office-qa", {"sha": SHA}),
                 ("released", "claude-duet", {"status": "open"}))
    assert (await _past(sqlite_db)).barred == {PRINCIPAL}


async def test_handed_branch_is_read_from_an_older_release_note(sqlite_db, pickup) -> None:  # noqa: F811
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.fencing_token += 1
        await record_event(s, room="main", task_id="t1", kind="claimed", agent=PRINCIPAL,
                           fencing_token=task.fencing_token, data={"via": "next"})
        await record_event(s, room="main", task_id="t1", kind="released", agent=PRINCIPAL,
                           fencing_token=task.fencing_token,
                           text=f"PR {PR}, ветка office/t1-2, SHA {SHA}. Запрос на выпуск "
                                "получит claude-duet — checkpoint")
        await s.commit()
    handed = (await _past(sqlite_db)).handed[PRINCIPAL]
    assert (handed.pr, handed.branch, handed.sha) == (PR, "office/t1-2", SHA)


async def test_fourth_rework_goes_to_the_coordinator(sqlite_db, pickup) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_in(ex, sqlite_db, broker)
    for rework in range(1, REWORK_LIMIT + 1):
        await _returned_by(sqlite_db, "claude-duet")
        await ex.tick()
        assert await _claims(sqlite_db) == rework + 1
    await _returned_by(sqlite_db, "claude-duet")
    await ex.tick()
    await ex.tick()
    assert await _claims(sqlite_db) == REWORK_LIMIT + 1
    past = await _past(sqlite_db)
    assert past.reworks[PRINCIPAL] == REWORK_LIMIT + 1
    assert past.refusal(PRINCIPAL, utc_naive_now()) == OVER_LIMIT
    assert await already_posted("main", f"broker-reworks:main:t1:{PRINCIPAL}:{REWORK_LIMIT + 1}")
    assert broker_pickup._SAID[(PRINCIPAL, "main", "t1")] == OVER_LIMIT
