"""Исполнителя убрали из настройки: отмена и дочитывание прогонов ограничены и укладываются в срок Docker."""
from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from pathlib import Path

import pytest
from test_office_broker_publication import _running, _task, env  # noqa: F401
from vera_shared.office.dispatch import issue
from vera_shared.office.executors import broker_stop

COMPOSE = (Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml").read_text(
    encoding="utf-8")
#: проверки доступа, запись освобождений в базу, закрытие остальных задач бота
RESERVE_S = 15


def test_grace_period_covers_the_stop_of_the_executors() -> None:
    block = re.search(r"^  bot-telegram:\n(.*?)(?=^  \S|\Z)", COMPOSE, re.S | re.M)
    assert block and "stop_signal: SIGTERM" in block.group(1)
    grace = int(re.search(r"stop_grace_period:\s*(\d+)s", block.group(1)).group(1))
    budget = broker_stop.STOP_CANCEL_S + broker_stop.STOP_WAIT_S + broker_stop.STOP_READ_S
    assert grace >= budget + RESERVE_S


@pytest.mark.asyncio
@pytest.mark.parametrize("hung", ["cancel", "events"])
async def test_silent_broker_does_not_hold_the_release(
        sqlite_db, env, monkeypatch, hung) -> None:  # noqa: F811
    for name in ("STOP_CANCEL_S", "STOP_WAIT_S", "STOP_READ_S"):
        monkeypatch.setattr(broker_stop, name, 0.05)
    # A slow runner can miss the five-second offer before the first tick. Only
    # extend the setup offer, never the shutdown budget or the release deadline.
    deadline = issue.offer_deadline
    with monkeypatch.context() as setup:
        setup.setattr(issue, "offer_deadline", lambda start, rnd: deadline(start, rnd) + timedelta(minutes=1))
        ex, broker = await _running(sqlite_db)
    run = ex.runs[("main", "t1")]
    assert run.active and run.run_id == 101 and (await _task(sqlite_db)).lease_holder

    entered = asyncio.Event()

    async def never(*_):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(broker, hung, never)
    broker.ends_on_cancel = False
    await asyncio.wait_for(ex.stop(cancel=True), 10)
    assert entered.is_set()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder) == ("open", None)
    assert ("cancellation not confirmed" if hung == "cancel" else "its end was not seen") in task.note
    assert "the next broker executor checks it first" in task.note
