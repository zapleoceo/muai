"""Broker completion releases execution before the independent owner delivery."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import help_worker, voice_step
from gateway.voice_command import accept_voice_command
from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_progress import RunOutcome
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_runs import release_settled
from vera_shared.office.executors.broker_voice import voice_answer
from vera_shared.room import tasks
from vera_shared.room.task_events import record_event
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    hand_to,
    help_cmd,
    queue_row,
    tasks_in,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("command_id", ["vc-example", "ptt-example"])
@pytest.mark.parametrize("receipt", [41, None, "refused"])
async def test_finish_before_delivery(sqlite_db, monkeypatch, command_id, receipt):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    brain = AsyncMock(side_effect=AssertionError("unexpected recomputation"))
    monkeypatch.setattr(voice_step, "ask_brain", brain)
    monkeypatch.setattr(voice_step, "save_event", AsyncMock())
    await accept_voice_command(help_cmd(command_id), x_internal_secret=SECRET)
    await voice_step.process_one(Recorder(), OWNER)
    card_id = f"help-{command_id}"
    if command_id.startswith("ptt-"):
        held = await tasks.claim(room=ROOM, task_id=card_id, agent="codex", lease_seconds=900)
        async with get_session() as db:
            await record_event(db, room=ROOM, task_id=card_id, kind="offer_accepted",
                               agent="codex", fencing_token=held["fencing_token"])
    else:
        await hand_to(ROOM, card_id, "codex")
    now = (await queue_row(command_id)).task_opened_at
    await help_worker.track_help(Recorder(), now + timedelta(minutes=6))
    assert (await queue_row(command_id)).help_state == "taken"
    [card] = await tasks_in(ROOM)
    who = LeaseHolder("codex", None, "test", 1, "codex")
    outcome = RunOutcome("completed", "OWNER_RESULT: Сумма равна двенадцати.")
    run = ActiveRun(ROOM, card_id, card.fencing_token, 42, published={"branch": None}, outcome=outcome)
    await release_settled(who, run, outcome)
    [card] = await tasks_in(ROOM)
    assert (card.status, card.lease_holder) == ("done", None)
    with pytest.raises(tasks.StaleLease):
        await release_settled(who, run, outcome)
    refused = receipt == "refused"
    send = AsyncMock(side_effect=[ConnectionRefusedError(), 41] if refused else None,
                     return_value=receipt)
    now = (await queue_row(command_id)).task_opened_at
    for minutes in (7, 9, 15):
        await help_worker.track_help(send, now + timedelta(minutes=minutes))
    assert send.await_count == (2 if refused else 1)
    assert "Сумма равна двенадцати." in send.await_args.args[1]
    row = await queue_row(command_id)
    assert row.help_state == ("closed" if receipt else "result_unknown")
    assert row.source.get("result_message_id") == (41 if refused else receipt)
    assert row.escalated_at is None
    brain.assert_not_awaited()


@pytest.mark.parametrize("detail", [
    "Только техническая заметка",
    "OWNER_RESULT: проверка pytest",
    "OWNER_RESULT: Ответ.\nСледующий шаг нужен.",
])
def test_checkpoint_does_not_finish_voice_card(monkeypatch, detail: str) -> None:
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    run = ActiveRun(ROOM, "help-ptt-example", 1, 42, published={"branch": None})
    assert voice_answer(run, RunOutcome("completed", detail)) is None
