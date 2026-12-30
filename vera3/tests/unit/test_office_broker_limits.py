"""Полное задание и отчёт доходят через границу серверного исполнителя."""
from __future__ import annotations

import json

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from test_office_broker_executor import _ready, env, router  # noqa: F401
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch import live
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.executors.broker_port import BrokerEvent
from vera_shared.office.executors.broker_progress import outcome_of, progress_text
from vera_shared.office.executors.broker_prompt import PROMPT_MAX, task_prompt
from vera_shared.office.executors.broker_repo import OfferedTask
from vera_shared.office.executors.broker_return_kinds import Rework
from vera_shared.office.executors.broker_run_state import ActiveRun, settled
from vera_shared.office.executors.developer_settings import DeveloperSettings

pytestmark = pytest.mark.asyncio


async def test_hundred_thousand_characters_reach_the_executor(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    executor = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    instruction = "Полное задание: " + "я" * (100_000 - len("Полное задание: "))
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, ("main", "t1"))
        row.next_action = instruction
        await session.commit()
    assert await live.offer_due(router(), "main", "t1") == 1
    await executor.tick()
    request, = broker.submitted
    assert instruction in request.prompt
    assert request.wall_timeout_s == request.idle_timeout_s == 10_800


async def test_long_remarks_and_note_are_preserved() -> None:
    remark, note = "Замечание " + "р" * 10_000, "Заметка " + "н" * 10_000
    prompt = task_prompt(OfferedTask("", 0, "main", "t", "muai", "title", note, "action",
                                     rework=Rework("Доработка", (remark,))))
    body = prompt.split("<<<UNTRUSTED_NOTES_")[1].split("\n")[1]
    assert json.loads(body) == {"remarks": [remark], "note": note}


async def test_oversized_task_is_refused_explicitly() -> None:
    with pytest.raises(ValueError, match="split the task"):
        task_prompt(OfferedTask("", 0, "main", "t", "muai", "title", None, "я" * PROMPT_MAX))


async def test_final_and_error_survive_the_checkpoint() -> None:
    final = "Итог " + "ф" * 10_000
    outcome = outcome_of([BrokerEvent(1, "run.completed", {"final_text": final})])
    assert outcome is not None and outcome.detail == final
    _, note = settled(ActiveRun("main", "t", 1, 123), outcome)
    assert final in note
    error = "Ошибка " + "о" * 10_000
    failed = outcome_of([BrokerEvent(2, "run.failed", {"error_class": "server", "message": error})])
    assert failed is not None and failed.detail == f"server: {error}"
    lines = [BrokerEvent(i, "file.changed", {"path": f"file-{i}.py"}) for i in range(500)]
    report = progress_text(lines)
    assert report is not None and len(report) > 3500 and "file-499.py" in report


@pytest.mark.parametrize("kind", ["codex", "claude"])
async def test_parallel_sixteen_and_time_defaults(kind: str) -> None:
    worker, = parse_workers(f"broker-{kind}={kind}:model@account/16")
    assert worker.max_parallel == 16
    settings = DeveloperSettings("model", None, 16)
    assert settings.wall_timeout_s == settings.idle_timeout_s == 10_800
