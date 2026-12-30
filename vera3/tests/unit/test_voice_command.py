"""Голосовое поручение: приём в шлюзе → очередь → ответ владельцу в Telegram.

Закрепляем: без секрета шлюз не пишет ничего; ретрай слушателя не задваивает
поручение; бот отвечает двумя сообщениями (подтверждение и результат) тем же
путём, что на текст; адресат — только владелец, а без него воркер молчит.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import voice_failures, voice_step, voice_worker
from bot_telegram.brain import BrainAnswer
from bot_telegram.owner_notices import deliver_notices
from fastapi import HTTPException
from gateway.voice_command import VoiceCommand, accept_voice_command
from pydantic import ValidationError
from sqlalchemy import select, update
from vera_shared import voice_commands
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.timeutil import utc_naive_now

SECRET = "test-internal-secret"
OWNER = 169510539
TEST_INSTRUCTION = "срочно напиши мне что-то в телеграм"


def _cmd(command_id: str = "vc-1", instruction: str = TEST_INSTRUCTION,
         spoken_at: datetime | None = None) -> VoiceCommand:
    # Время — «сейчас», а не дата-константа: у бота есть срок годности
    # поручения (MAX_AGE), и тест с фиксированной датой начал бы падать сам
    # собой через полчаса после неё.
    return VoiceCommand(command_id=command_id, instruction=instruction,
                        spoken_at=spoken_at or datetime.now(UTC),
                        app="zoom.exe", window_title="Созвон")


async def _rows(get_session, model):
    async with get_session() as s:
        return list((await s.execute(select(model))).scalars())


class TestGateway:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("secret", [None, "", "wrong"])
    async def test_without_secret_nothing_is_written(self, sqlite_db, secret):
        with pytest.raises(HTTPException) as exc:
            await accept_voice_command(_cmd(), x_internal_secret=secret)
        assert exc.value.status_code == 401
        assert await _rows(sqlite_db, VoiceCommandRow) == []
        assert await _rows(sqlite_db, EventRow) == []

    @pytest.mark.asyncio
    async def test_command_becomes_event_and_queue_row(self, sqlite_db):
        result = await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        assert result.ok and not result.deduped
        [event] = await _rows(sqlite_db, EventRow)
        assert event.id == result.event_id
        assert event.source == "voice_command"
        assert TEST_INSTRUCTION in event.content_text
        assert event.triage_status == "pending"          # попадёт в поиск
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert (row.status, row.event_id) == ("pending", event.id)

    @pytest.mark.asyncio
    async def test_retry_of_same_command_is_deduped(self, sqlite_db):
        first = await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        again = await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        assert again.deduped and again.event_id == first.event_id
        assert len(await _rows(sqlite_db, EventRow)) == 1
        assert len(await _rows(sqlite_db, VoiceCommandRow)) == 1

    def test_empty_instruction_is_rejected(self):
        with pytest.raises(ValidationError):
            _cmd(instruction="")


class TestOwnerAttribution:
    """«Я» в истории — только голос, который слушатель признал владельцем."""

    async def _author(self, sqlite_db, **fields) -> tuple[str, str]:
        body = VoiceCommand(command_id="vc-a", instruction=TEST_INSTRUCTION,
                            spoken_at=datetime.now(UTC), **fields)
        await accept_voice_command(body, x_internal_secret=SECRET)
        [event] = await _rows(sqlite_db, EventRow)
        return event.metadata_["author_role"], event.metadata_["author_label"]

    @pytest.mark.asyncio
    async def test_own_confident_without_doubts_is_self(self, sqlite_db):
        assert await self._author(sqlite_db, guard="own", guard_version=2,
                                  confidence=1.0) == ("self", "Я")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fields", [
        {"guard": "blind", "guard_version": 2, "confidence": 1.0},
        {"guard": "own", "confidence": 1.0},
        {"guard": "own", "guard_version": 1, "confidence": 1.0},
        {"guard": "own", "guard_version": "x", "confidence": 1.0},
        {"guard": "echo", "confidence": 1.0},
        {"guard": "own", "confidence": 0.7},
        {"guard": "own", "confidence": 1.0, "doubts": ["blind"]},
        {"guard": "own"},
        {"confidence": 1.0},
        {},
    ], ids=["v2-blind", "legacy-own", "v1-own", "junk-version", "echo", "low", "doubt", "no-confidence", "old-listener",
            "bare"])
    async def test_anything_else_is_unverified(self, sqlite_db, fields):
        role, label = await self._author(sqlite_db, **fields)
        assert role == "unverified" and label != "Я"

    @pytest.mark.asyncio
    async def test_guard_is_kept_in_queue_source(self, sqlite_db):
        await self._author(sqlite_db, guard="blind", guard_version=2,
                           confidence=0.7)
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert (row.source["guard"], row.source["guard_version"]) == ("blind", 2)
        [event] = await _rows(sqlite_db, EventRow)
        assert event.metadata_["guard_version"] == 2

    def test_unknown_guard_is_rejected(self):
        with pytest.raises(ValidationError):
            VoiceCommand(command_id="vc-x", instruction=TEST_INSTRUCTION,
                         spoken_at=datetime.now(UTC), guard="owner")


async def _set_row(get_session, **values) -> None:
    async with get_session() as s:
        await s.execute(update(VoiceCommandRow).values(**values))


async def _make_due(get_session) -> None:
    """Пауза ретрая истекла — не ждать её в тесте по-настоящему."""
    await _set_row(get_session, next_attempt_at=None)


def _answer() -> BrainAnswer:
    return BrainAnswer(raw="Пишу: всё в порядке.", provider="p", cost_usd=0.0,
                       n_results=0, n_history=0)


class _Send:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def __call__(self, html: str, plain: str) -> int:
        self.sent.append(plain)
        return len(self.sent)


class TestWorker:
    @pytest.mark.asyncio
    async def test_owner_gets_ack_then_result(self, sqlite_db):
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        send = _Send()
        ask = AsyncMock(return_value=_answer())
        with patch.object(voice_step, "ask_brain", ask), \
             patch.object(voice_step, "save_event", AsyncMock()) as saved:
            assert await voice_step.process_one(send, OWNER) is True
            assert await voice_step.process_one(send, OWNER) is False
        assert send.sent[0] == f"Услышала: „{TEST_INSTRUCTION}“. Делаю."
        assert send.sent[1].startswith("Пишу: всё в порядке.")
        assert len(send.sent) == 2
        # Тот же путь, что у текстового сообщения: вопрос мозгу — текстом
        # поручения, в чате владельца; ответ записан событием.
        ask.assert_awaited_once_with(TEST_INSTRUCTION, OWNER, OWNER)
        saved.assert_awaited_once()
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.status == "done" and row.instruction == ""

    @pytest.mark.asyncio
    async def test_late_command_is_reported_not_executed(self, sqlite_db):
        spoken = datetime.now(UTC) - timedelta(hours=2)
        await accept_voice_command(_cmd(spoken_at=spoken), x_internal_secret=SECRET)
        send = _Send()
        ask = AsyncMock(return_value=_answer())
        with patch.object(voice_step, "ask_brain", ask),              patch.object(voice_step, "save_event", AsyncMock()):
            assert await voice_step.process_one(send, OWNER) is True
        ask.assert_not_awaited()
        assert len(send.sent) == 1
        assert send.sent[0].startswith("Поручение дошло с опозданием (120 мин)")
        assert TEST_INSTRUCTION in send.sent[0]
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.status == "done"

    @pytest.mark.asyncio
    async def test_fresh_command_within_limit_is_executed(self, sqlite_db):
        spoken = datetime.now(UTC) - timedelta(minutes=10)
        await accept_voice_command(_cmd(spoken_at=spoken), x_internal_secret=SECRET)
        send = _Send()
        ask = AsyncMock(return_value=_answer())
        with patch.object(voice_step, "ask_brain", ask),              patch.object(voice_step, "save_event", AsyncMock()):
            await voice_step.process_one(send, OWNER)
        ask.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failed_answer_is_retried_without_second_ack(self, sqlite_db):
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        send = _Send()
        ask = AsyncMock(side_effect=[RuntimeError("search down"), _answer()])
        with patch.object(voice_step, "ask_brain", ask), \
             patch.object(voice_step, "save_event", AsyncMock()):
            await voice_step.process_one(send, OWNER)
            [row] = await _rows(sqlite_db, VoiceCommandRow)
            assert row.status == "pending"
            await _make_due(sqlite_db)
            await voice_step.process_one(send, OWNER)
        assert sum(m.startswith("Услышала") for m in send.sent) == 1
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.status == "done"

    @pytest.mark.asyncio
    async def test_retry_waits_instead_of_running_back_to_back(self, sqlite_db):
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        ask = AsyncMock(side_effect=RuntimeError("search down"))
        with patch.object(voice_step, "ask_brain", ask), \
             patch.object(voice_step, "save_event", AsyncMock()):
            assert await voice_step.process_one(_Send(), OWNER) is True
            assert await voice_step.process_one(_Send(), OWNER) is False
        assert ask.await_count == 1

    @pytest.mark.asyncio
    async def test_last_failure_tells_owner_and_clears_text(self, sqlite_db):
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        send = _Send()
        ask = AsyncMock(side_effect=RuntimeError(f"search down: {TEST_INSTRUCTION}"))
        with patch.object(voice_step, "ask_brain", ask), \
             patch.object(voice_step, "save_event", AsyncMock()):
            for _ in range(3):
                await _make_due(sqlite_db)
                await voice_step.process_one(send, OWNER)
        await voice_failures.notify_failed(send)
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert (row.status, row.instruction) == ("error", "")
        assert row.notified_at is not None
        assert send.sent[-1] == f"Не смогла выполнить поручение: „{TEST_INSTRUCTION}“."
        # В колонку error — только тип, не текст исключения с поручением.
        assert row.error == "RuntimeError"

    @pytest.mark.asyncio
    async def test_failed_notification_is_kept_and_repeated_after_a_pause(self, sqlite_db):
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        await _set_row(sqlite_db, status="error", attempts=3)
        flaky = AsyncMock(side_effect=[RuntimeError("telegram down"), 1])
        assert await voice_failures.notify_failed(flaky) == 0
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.notified_at is not None and TEST_INSTRUCTION in row.source["owner_notice"]["text"]
        assert await voice_failures.notify_failed(flaky) == 0 and flaky.await_count == 1
        later = utc_naive_now() + timedelta(minutes=2)
        assert await deliver_notices(flaky, later) == 1
        assert await deliver_notices(flaky, later) == 0
        assert flaky.await_count == 2

    @pytest.mark.asyncio
    async def test_one_failed_notification_does_not_stop_the_others(self, sqlite_db):
        await accept_voice_command(_cmd("vc-1"), x_internal_secret=SECRET)
        await accept_voice_command(_cmd("vc-2"), x_internal_secret=SECRET)
        await _set_row(sqlite_db, status="error", attempts=3)
        flaky = AsyncMock(side_effect=[RuntimeError("telegram down"), 1])
        assert await voice_failures.notify_failed(flaky) == 1

    @pytest.mark.asyncio
    async def test_no_failure_message_over_a_delivered_answer(self, sqlite_db):
        """Ответ ушёл, а упала запись события на последней попытке."""
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        await _set_row(sqlite_db, attempts=2)
        send = _Send()
        with patch.object(voice_step, "ask_brain", AsyncMock(return_value=_answer())), \
             patch.object(voice_step, "save_event",
                          AsyncMock(side_effect=RuntimeError("gateway down"))):
            await voice_step.process_one(send, OWNER)
        await voice_failures.notify_failed(send)
        assert not any(m.startswith("Не смогла") for m in send.sent)
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.status == "error" and row.notified_at is not None

    @pytest.mark.asyncio
    async def test_command_that_crashes_every_time_ends_in_error(self, sqlite_db):
        """Процесс падает посреди поручения — строка висит в processing."""
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        await _set_row(sqlite_db, status="processing", attempts=3,
                       updated_at=datetime(2026, 1, 1))
        send = _Send()
        assert await voice_commands.revive_stale() == 1
        await voice_failures.notify_failed(send)
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert (row.status, row.instruction) == ("error", "")
        assert await voice_step.process_one(send, OWNER) is False
        assert send.sent == [f"Не смогла выполнить поручение: „{TEST_INSTRUCTION}“."]

    @pytest.mark.asyncio
    async def test_stale_command_with_attempts_left_is_retried(self, sqlite_db):
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        await _set_row(sqlite_db, status="processing", attempts=1,
                       updated_at=datetime(2026, 1, 1))
        assert await voice_commands.revive_stale() == 0
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.status == "pending"

    @pytest.mark.asyncio
    async def test_answer_already_sent_is_not_sent_again_after_restart(self, sqlite_db):
        """Ответ ушёл, процесс упал до finish — перезапуск только закрывает строку."""
        await accept_voice_command(_cmd(), x_internal_secret=SECRET)
        await _set_row(sqlite_db, acked_at=datetime(2026, 9, 30),
                       answered_at=datetime(2026, 9, 30))
        send = _Send()
        ask = AsyncMock(return_value=_answer())
        with patch.object(voice_step, "ask_brain", ask), \
             patch.object(voice_step, "save_event", AsyncMock()):
            assert await voice_step.process_one(send, OWNER) is True
        assert send.sent == [] and ask.await_count == 0
        [row] = await _rows(sqlite_db, VoiceCommandRow)
        assert row.status == "done"

    @pytest.mark.asyncio
    async def test_no_owner_means_no_work(self):
        claim = AsyncMock()
        with patch.object(voice_step, "claim_command", claim):
            await voice_worker.run_forever(_Send(), 0)
        claim.assert_not_awaited()


class TestOnlyOwner:
    @pytest.mark.asyncio
    async def test_bot_sends_first_only_to_owner(self):
        from bot_telegram import bot as bot_mod
        sent = AsyncMock(return_value=type("M", (), {"message_id": 7})())
        with patch.object(bot_mod.bot, "send_message", sent):
            assert await bot_mod.send_to_owner("<b>x</b>", "x") == 7
        assert sent.await_args.args[0] == OWNER

    @pytest.mark.asyncio
    async def test_bot_refuses_to_send_without_owner(self):
        from bot_telegram import bot as bot_mod
        sent = AsyncMock()
        with patch.object(bot_mod, "OWNER_ID", 0), \
             patch.object(bot_mod.bot, "send_message", sent), \
             pytest.raises(RuntimeError):
            await bot_mod.send_to_owner("x", "x")
        sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_throttle_keeps_command_until_recovery(sqlite_db, monkeypatch):
    await accept_voice_command(_cmd(), x_internal_secret=SECRET)
    now = voice_commands.utc_naive_now()
    monkeypatch.setattr(voice_commands, "utc_naive_now", lambda: now)
    for attempt in range(1, 21):
        row = await voice_commands.claim_command()
        assert row.attempts == attempt
        assert await voice_commands.fail_command("vc-1", "BrainError HTTP 429", attempt) == "pending"
        assert await voice_commands.claim_command() is None
        pause = voice_commands.retry_delay(attempt)
        assert pause <= timedelta(minutes=15)
        now += pause
    assert (await voice_commands.claim_command()).attempts == 21
    await voice_commands.finish_command("vc-1")
    assert await voice_commands.claim_command() is None


@pytest.mark.asyncio
async def test_throttle_cannot_renew_expired_voice_command(sqlite_db):
    await accept_voice_command(_cmd(), x_internal_secret=SECRET)
    now = voice_commands.utc_naive_now()
    await _set_row(sqlite_db, attempts=5, error="BrainError HTTP 429", acked_at=now,
                   spoken_at=now - timedelta(minutes=31))
    with patch.object(voice_step, "ask_brain", AsyncMock()) as brain:
        await voice_step.process_one(_Send(), OWNER)
        brain.assert_not_awaited()
    assert (await voice_commands.claim_command()) is None
