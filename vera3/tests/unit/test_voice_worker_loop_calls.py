"""Голосовой цикл бота зовёт `revive_stale`, но не на каждом проходе.

Без этого вызова строки, застрявшие в работе после падения бота, остаются в очереди навсегда.
Чтобы тест упал, уберите из `run_forever` (bot_telegram/voice_worker.py) строку
`await revive_stale()`.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest
from bot_telegram import voice_worker

PASSES = 3


@pytest.fixture
def loop_parts(monkeypatch):
    """Подмены того, что зовёт цикл. Третий `process_one` обрывает цикл, как отмена задачи."""
    parts = {name: AsyncMock() for name in ("revive_stale", "notify_failed", "track_help",
                                            "deliver_notices")}
    passes = 0

    async def process_one(send, owner_id, resolving):
        nonlocal passes
        passes += 1
        if passes == PASSES:
            raise asyncio.CancelledError
        return True  # занят: цикл не засыпает

    for name, fake in parts.items():
        monkeypatch.setattr(voice_worker, name, fake)
    monkeypatch.setattr(voice_worker, "process_one", process_one)
    return parts


@pytest.mark.asyncio
async def test_loop_revives_stale_commands_once_per_interval(loop_parts):
    with pytest.raises(asyncio.CancelledError):
        await voice_worker.run_forever(AsyncMock(), owner_id=1)
    assert loop_parts["revive_stale"].await_count == 1
    for name in ("notify_failed", "track_help", "deliver_notices"):
        assert loop_parts[name].await_count == 1


@pytest.mark.asyncio
async def test_loop_revives_again_when_the_interval_is_over(loop_parts, monkeypatch):
    monkeypatch.setattr(voice_worker, "REVIVE_EVERY_S", 0.0)
    with pytest.raises(asyncio.CancelledError):
        await voice_worker.run_forever(AsyncMock(), owner_id=1)
    assert loop_parts["revive_stale"].await_count == PASSES


@pytest.mark.asyncio
async def test_notices_are_checked_again_after_the_interval(loop_parts, monkeypatch):
    monkeypatch.setattr(voice_worker, "NOTICE_EVERY_S", 0.0)
    with pytest.raises(asyncio.CancelledError):
        await voice_worker.run_forever(AsyncMock(), owner_id=1)
    for name in ("notify_failed", "track_help", "deliver_notices"):
        assert loop_parts[name].await_count == PASSES
