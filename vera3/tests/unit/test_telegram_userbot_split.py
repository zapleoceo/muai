"""Приём Telegram разделён на модули: внешние имена и параметры прежние."""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "test")
    monkeypatch.setenv("TELEGRAM_PHONE", "test")
    from ingestor_telegram import (
        message_save,
        telegram_receivers,
        userbot,
        userbot_session,
    )

    return message_save, telegram_receivers, userbot, userbot_session


def _params(fn):
    return list(inspect.signature(fn).parameters)


def test_public_names_and_parameters(modules):
    message_save, receivers, userbot, session = modules
    assert _params(message_save.save_message) == ["client", "msg", "slot", "me_id"]
    assert inspect.iscoroutinefunction(message_save.save_message)
    assert issubclass(message_save.SessionChanged, Exception)
    assert _params(session.load_session_string) == []
    assert {"API_ID", "API_HASH", "PHONE", "SPOOL_DIR"} <= set(vars(session))
    assert _params(userbot.main) == []
    methods = {
        "media": ["self", "slot_id"],
        "route": ["self", "scope", "receive", "send"],
        "listen": ["self", "slot"],
        "reconcile": ["self", "slots"],
        "watch": ["self"],
    }
    for name, params in methods.items():
        assert _params(getattr(receivers.TelegramReceivers, name)) == params


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_entity_sync_failure_logs_only_exception_type(modules, caplog):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    message_save = modules[0]
    secret = "Аня +79990001122"
    class User(SimpleNamespace):
        """Имя класса даёт тип чата «user», как у объекта Telethon."""

    me = User(id=1, first_name="Дима", last_name=None, username="me")
    peer = User(id=2, first_name="Аня", last_name=None, username="anya")
    chat = User(id=2, first_name="Аня", username="anya")
    msg = SimpleNamespace(
        id=11, message="привет", text="привет",
        date=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
        get_chat=AsyncMock(return_value=chat),
        get_sender=AsyncMock(return_value=peer),
    )
    client = SimpleNamespace(get_me=AsyncMock(return_value=me))
    failing = AsyncMock(side_effect=RuntimeError(f"params: {secret}"))
    with patch.object(message_save, "own_message_count", AsyncMock(return_value=3)), \
         patch.object(message_save, "min_own_messages", AsyncMock(return_value=1)), \
         patch.object(message_save, "sync_message_entities", failing), \
         caplog.at_level("WARNING"):
        assert await message_save.save_message(client, msg) is True
    text = caplog.text
    assert "entity_sync failed: RuntimeError" in text
    for leaked in ("Аня", "79990001122", "params"):
        assert leaked not in text


def test_no_adapters_and_size_limit(modules):
    message_save, receivers, userbot, session = modules
    for name in ("save_message", "SessionChanged", "load_session_string"):
        assert not hasattr(userbot, name)
    for module in (message_save, receivers, session, userbot):
        assert len(Path(module.__file__).read_text().splitlines()) <= 200
