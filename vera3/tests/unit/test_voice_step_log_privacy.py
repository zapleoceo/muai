"""Голосовой шаг не пишет текст речи в журнал: ни при успехе, ни при ошибке.

Текст в тестах вымышленный. Чтобы тест упал, добавьте `row.instruction` в аргументы
`log.info` (успех) или замените `type(e).__name__` на `e` в `log.warning` (ошибка) в
bot_telegram/voice_step.py.
"""
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import voice_step
from vera_shared.timeutil import utc_naive_now

SPEECH = "Передай вымышленному Фёдору код орхидея-7731"
SECRET = "орхидея-7731"
LOGGER = "bot_telegram.voice_worker"


@pytest.fixture
def step(monkeypatch):
    """Одна обычная команда без помощи: ответ мозга идёт владельцу, всё внешнее подменено."""
    row = SimpleNamespace(
        command_id="cmd-1", help_state=None, spoken_at=utc_naive_now() - timedelta(seconds=5),
        answered_at=None, acked_at=None, task_id=None, kind="command", source="voice",
        instruction=SPEECH, attempts=1)
    fakes = {
        "claim_command": AsyncMock(return_value=row),
        "say": AsyncMock(), "mark_acked": AsyncMock(), "mark_answered": AsyncMock(),
        "finish_command": AsyncMock(), "save_event": AsyncMock(),
        "deliver_answer": AsyncMock(return_value=77),
        "ask_brain": AsyncMock(return_value=SimpleNamespace(raw="готово")),
        "fail_command": AsyncMock(return_value="retry"),
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(voice_step, name, fake)
    monkeypatch.setattr(voice_step, "undecided", lambda _row: False)
    monkeypatch.setattr(voice_step, "about_it_step", lambda _text: False)
    monkeypatch.setattr(voice_step, "in_work_window", lambda _source: False)
    monkeypatch.setattr(voice_step, "ack_text", lambda _text: "принято")
    return fakes


def _written(caplog) -> str:
    """Всё, что попало бы в журнал: текст записей и трассировки."""
    formatter = logging.Formatter()
    return "\n".join(formatter.format(r) for r in caplog.records if r.name == LOGGER)


@pytest.mark.asyncio
async def test_success_does_not_log_the_speech(step, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    assert await voice_step.process_one(AsyncMock(), owner_id=1)
    step["finish_command"].assert_awaited_once()
    written = _written(caplog)
    assert "cmd-1" in written and "выполнено" in written, "запись о шаге есть"
    assert SECRET not in written and SPEECH not in written


@pytest.mark.asyncio
async def test_failure_does_not_log_the_speech_even_inside_the_error(step, caplog):
    step["ask_brain"].side_effect = RuntimeError(f"сбой на тексте: {SPEECH}")
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    assert await voice_step.process_one(AsyncMock(), owner_id=1)
    step["fail_command"].assert_awaited_once_with("cmd-1", "RuntimeError", 1)
    written = _written(caplog)
    assert "cmd-1" in written and "не выполнено" in written, "запись об ошибке есть"
    assert SECRET not in written and SPEECH not in written
