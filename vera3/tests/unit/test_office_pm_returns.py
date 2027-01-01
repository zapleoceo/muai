"""Сданную карточку возвращают PM и ответ на вопрос. PR в очереди выпуска они не трогают."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_wait_kit import KEY, _open, _pickup, _tick
from sqlalchemy import select
from test_office_broker_executor import PRINCIPAL, env  # noqa: F401
from test_office_broker_rework import (  # noqa: F401
    FREE,
    PR,
    QA,
    SHA,
    TAKE,
    _past,
    _runs,
    _submitted_card,
    _write,
    fresh_lines,
)
from test_office_self_pickup_broker import _question, pickup  # noqa: F401
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import block_retry, pm_engine
from vera_shared.office.auto_release import HAND_IN
from vera_shared.office.executors.broker_return_state import SUBMITTED
from vera_shared.room import questions
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

REASON = "PM снял блокировку по правилу: повтори проверку"
PM_BACK = ("watchdog_action", "watchdog", {"action": "pm_requeue", "block": "rule"}, REASON)
REVIEW = ("review", PRINCIPAL, None)
LIVE_PR = ("metadata_updated", "claude", {**QA, "action": HAND_IN})


async def test_pm_return_gives_one_run_with_the_reason_and_the_past_work(sqlite_db, pickup) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, PM_BACK)
    await _write(sqlite_db, PM_BACK)  # повтор до новой сдачи второй доработкой не считается
    assert (await _past(sqlite_db)).reworks == 1
    assert await _runs(ex, broker) == 1
    prompt = broker.submitted[0].prompt
    assert all(part in prompt for part in ("доработка №1 после возврата PM", REASON, PR, "office/t1", SHA))
    assert prompt.count(REASON) == 1


async def test_second_pm_return_gives_exactly_one_more_run(sqlite_db, pickup) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    for number in (1, 2):
        await _write(sqlite_db, PM_BACK)
        assert await _runs(ex, broker) == number
        assert (await _past(sqlite_db)).refusal(PRINCIPAL, utc_naive_now()) == SUBMITTED


@pytest.mark.parametrize("by", ["pm", "dot"])
async def test_answer_returns_the_submitted_card(sqlite_db, pickup, by) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    qid = await _question(sqlite_db)
    await questions.answer(room="main", task_id="t1", qid=qid, text="Формат ДД.ММ", by=by)
    past = await _past(sqlite_db)
    assert past.rework and past.remarks == ("Формат ДД.ММ",)
    assert await _runs(ex, broker) == 1
    assert "после ответа на вопрос карточки" in broker.submitted[0].prompt


@pytest.mark.parametrize("handed", [(REVIEW,), (TAKE, LIVE_PR)], ids=["server-executor", "live-agent"])
async def test_pull_request_in_the_release_queue_stays_there(sqlite_db, pickup, handed) -> None:  # noqa: F811
    ex, broker = await _submitted_card(sqlite_db)
    await _write(sqlite_db, *handed, PM_BACK)
    assert await _runs(ex, broker) == 0
    await _write(sqlite_db, TAKE, FREE, PM_BACK)  # сдача кончилась: карточку снова взяли и отпустили
    assert await _runs(ex, broker) == 1


async def _blocked(db, runs: int, *, pr: str | None = None, review: bool = False) -> None:
    """Серверный исполнитель несколько раз подряд закончил прогон одинаково, номера прогонов разные."""
    await _open(db)
    now = utc_naive_now()
    async with db() as s:
        row = await s.get(RoomTaskRow, KEY)
        row.status, row.lease_holder, row.lease_until, row.fencing_token = "blocked", None, None, runs
        for fence in range(1, runs + 1):
            mark = {"state": "settled", "key": f"k{fence}",
                    "handed": {"branch": "office/t1" if pr else None, "sha": None, "pr": pr}}
            note = f"изменений в репозитории нет — checkpoint: broker run {700 + fence}, seq {fence}, completed"
            for kind, text, data in (("claimed", None, {"via": "next"}), ("progress", None, {"broker_run": mark}),
                                     ("released", note, {"status": "blocked"})):
                s.add(RoomTaskEventRow(room=KEY[0], task_id=KEY[1], kind=kind, agent=PRINCIPAL, text=text,
                                       fencing_token=fence, at=now, data=data))
                await s.flush()
        if review:
            s.add(RoomTaskEventRow(room=KEY[0], task_id=KEY[1], kind="review", agent=PRINCIPAL,
                                   fencing_token=runs, at=now))


async def test_blocked_run_without_changes_reaches_pickup(sqlite_db, monkeypatch) -> None:
    await _blocked(sqlite_db, 1)
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(minutes=2))


async def test_pm_does_not_return_a_card_in_the_release_queue(sqlite_db, monkeypatch) -> None:
    await _blocked(sqlite_db, 1, pr=PR, review=True)
    assert await _tick(monkeypatch, utc_naive_now() + timedelta(hours=1)) == []


async def test_same_outcome_of_three_runs_waits_for_pm(sqlite_db, monkeypatch) -> None:
    await _blocked(sqlite_db, 3)
    monkeypatch.setattr(pm_engine, "takes_new", lambda: True)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, KEY)
        assert not await block_retry.ready(s, row, utc_naive_now() + timedelta(days=1))
        assert row.waiting_until is None  # таймер закрыл бы карточку от разбора PM
        assert [step["text"] for step in row.steps] == [
            "PM: устранить повторную помеху — изменений в репозитории нет"]
        added = await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "metadata_updated"))
        assert len(list(added)) == 1


async def test_without_the_pm_role_the_same_card_still_returns(sqlite_db, monkeypatch) -> None:
    await _blocked(sqlite_db, 3)
    monkeypatch.setattr(pm_engine, "takes_new", lambda: False)
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(minutes=5))
