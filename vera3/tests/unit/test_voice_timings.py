"""Маршрут предварительного ответа и замер этапов (живой случай 06.12.2026).

`help-vc-f0bcdb336602057d` «Что сегодня на веранде? Какие события»: у Веры ~1 с до
«передала Dot», ACK dot через 50 с, квитанция финала — через 67 с от очереди.
Закрепляем, почему это был handoff, и что приём, ACK и Telegram видны раздельно.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import messages
from vera_shared.voice_help.quick_route import quick_question
from vera_shared.voice_help.status_read import voice_status_for_task
from vera_shared.voice_help.timings import stage_timings
from voice_help_kit import ROOM, Recorder, help_cmd

VERANDA = "Что сегодня на веранде? Какие события"
T0 = datetime(2026, 12, 6, 12, 15, 13)


@pytest.mark.parametrize(("text", "quick"), [
    (VERANDA, False),                       # «сегодня» — свежий факт, своего источника афиши у Веры нет
    ("Срочно: что сегодня на веранде", False),
    ("какие события на веранде на этой неделе", True),  # без «сегодня» мозг пробует сам и может отказать
    ("17 в квадрате сколько", True),
    ("столица Вьетнама?", True),
    ("какой курс доллара сегодня", False),
    ("напиши Ольге про афишу на сегодня", False),
])
def test_route_of_real_and_neighbour_wordings(text, quick):
    assert quick_question(text) is quick


def _row(**source) -> VoiceCommandRow:
    return VoiceCommandRow(command_id="vc-t", instruction=VERANDA, spoken_at=T0,
                           created_at=T0 + timedelta(seconds=12.9),
                           taken_at=T0 + timedelta(seconds=68.7), task_id="help-vc-t",
                           source=source)


def _iso(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def test_stages_are_measured_from_their_own_marks():
    row = _row(preliminary={"state": "sent", "settled_at": _iso(13.8), "kind": "handoff"},
               delivery={"state": "sent", "settled_at": _iso(79.6) + "Z"})
    got = stage_timings(row, T0 + timedelta(seconds=15.6), T0 + timedelta(seconds=65.7))
    assert got == {"intake_s": 12.9, "preliminary_s": 0.9, "dispatch_s": 2.7, "ack_s": 50.1,
                   "accept_s": 53.1, "receipt_s": 66.7, "total_s": 79.6}


def test_missing_marks_are_none_not_zero():
    got = stage_timings(_row(delivery={"state": "unknown", "settled_at": _iso(70)}), None, None)
    assert got["intake_s"] == 12.9
    assert {k for k, v in got.items() if v is None} == {
        "preliminary_s", "dispatch_s", "ack_s", "accept_s", "receipt_s", "total_s"}


def test_confirmed_preliminary_counts_as_receipt():
    row = _row(preliminary={"state": "sent", "settled_at": _iso(14.0), "kind": "answer"},
               execution_outcome="preliminary_confirmed")
    got = stage_timings(row, None, None)
    assert (got["preliminary_s"], got["receipt_s"], got["total_s"]) == (1.1, 1.1, 14.0)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_voice_status_exposes_timings_with_dispatch_ack(monkeypatch):
    from unittest.mock import AsyncMock, patch

    from bot_telegram import preliminary, voice_worker
    from bot_telegram.brain import BrainAnswer
    from gateway.voice_command import accept_voice_command
    from voice_help_kit import OWNER, SECRET

    await accept_voice_command(help_cmd("vc-t", instruction=VERANDA), x_internal_secret=SECRET)
    quick = AsyncMock(return_value=BrainAnswer(raw="x", provider="p", cost_usd=0.0,
                                               n_results=0, n_history=0))
    with patch.object(preliminary, "ask_brain", quick), patch.object(voice_worker, "ask_brain", AsyncMock()):
        await voice_worker.process_one(Recorder(), OWNER)
    quick.assert_not_awaited()
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, "vc-t")
        row.created_at = row.spoken_at  # SQLite CURRENT_TIMESTAMP режет доли секунды
        row.taken_at = row.spoken_at + timedelta(seconds=60)
        task_id = row.task_id
    await messages.post_message(room=ROOM, message_id=f"dispatch-{task_id}", from_agent="vera",
                                body="ждёт исполнителя", to_agent="dot", status="request",
                                task_id=task_id)
    await messages.post_message(room=ROOM, message_id=f"received-dispatch-{task_id}",
                                from_agent="dot", body="Получил", to_agent="vera",
                                in_reply_to=f"dispatch-{task_id}", status="ack")
    status = await voice_status_for_task(ROOM, task_id)
    timings = status["timings"]
    assert status["preliminary"]["kind"] == "handoff" and status["dispatch_ack"]
    assert timings["intake_s"] is not None and timings["preliminary_s"] is not None
    assert timings["ack_s"] is not None and timings["accept_s"] is not None
    assert timings["receipt_s"] is None and timings["total_s"] is None
