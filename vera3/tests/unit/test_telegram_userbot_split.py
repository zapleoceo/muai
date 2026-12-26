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
    from ingestor_telegram import message_save, telegram_receivers, userbot, userbot_session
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


def test_no_adapters_and_size_limit(modules):
    message_save, receivers, userbot, session = modules
    for name in ("save_message", "SessionChanged", "TelegramReceivers", "load_session_string"):
        assert not hasattr(userbot, name)
    for module in (message_save, receivers, session, userbot):
        assert len(Path(module.__file__).read_text().splitlines()) <= 200
