"""Приём Telegram: очередь на диске работает вместе с приёмом, живое сообщение идёт через неё."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ingestor_telegram import message_spool
from ingestor_telegram.message_spool import MessageSpool
from telethon.tl import patched, types

pytestmark = pytest.mark.asyncio
SLOT = SimpleNamespace(id="primary", encrypted="x", name="Основной", revision=1, active=True)


class Idle:
    """Подбор пропущенных сообщений: здесь не нужен, только живёт, пока живёт приём."""

    def __init__(self, *_args, **_kwargs):
        pass

    async def run(self):
        await asyncio.Event().wait()


def _message(msg_id=5):
    return patched.Message(id=msg_id, peer_id=types.PeerUser(42), message="вымышленный текст",
                           from_id=types.PeerUser(42), date=datetime(2026, 12, 25, tzinfo=UTC))


async def _until(condition):
    async with asyncio.timeout(8):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_SECRET", "unit-test-secret")
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "test")
    monkeypatch.setenv("TELEGRAM_PHONE", "test")
    monkeypatch.setattr(message_spool, "RETRY_FIRST_S", 0.0)
    from ingestor_telegram import avatar_backfill
    from ingestor_telegram import telegram_receivers as receivers

    handlers, drop = [], asyncio.Event()
    client = MagicMock()
    client._self_id = 1
    client._mb_entity_cache = SimpleNamespace(get=lambda _id: None)
    client.on = lambda _event: lambda fn: handlers.append(fn) or fn
    client.connect = AsyncMock()
    client.is_user_authorized = AsyncMock(return_value=True)
    client.get_me = AsyncMock(return_value=SimpleNamespace(id=1))
    client.disconnect = AsyncMock()
    client.run_until_disconnected = AsyncMock(side_effect=drop.wait)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(receivers, "TelegramClient", lambda *_args: client)
    monkeypatch.setattr(receivers, "StringSession", lambda s: s)
    monkeypatch.setattr(receivers, "decrypt", lambda s: s)
    monkeypatch.setattr(receivers, "telegram_active", AsyncMock(return_value=True))
    monkeypatch.setattr(receivers, "telegram_pulse", AsyncMock())
    monkeypatch.setattr(receivers, "Catchup", Idle)
    monkeypatch.setattr(receivers, "save_message", save)
    monkeypatch.setattr(receivers, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr(avatar_backfill, "run_avatar_backfill", AsyncMock())
    return SimpleNamespace(receivers=receivers.TelegramReceivers(), client=client, handlers=handlers,
                           drop=drop, save=save, folder=tmp_path / SLOT.id)


async def test_files_left_on_disk_are_saved_once_listening_starts(world):
    """Сломать: убрать spool.run() из списка задач в TelegramReceivers.listen — файл не разберут."""
    leftover = MessageSpool(world.folder, world.client, AsyncMock(side_effect=ConnectionError("db is down")))
    await leftover.store(_message(7))
    [file] = world.folder.iterdir()
    listening = asyncio.create_task(world.receivers.listen(SLOT))
    try:
        await _until(lambda: not file.exists())
    finally:
        world.drop.set()
        await listening
    [(_client, saved, slot, me_id)] = [call.args for call in world.save.await_args_list]
    assert (saved.id, saved.message, slot, me_id) == (7, "вымышленный текст", SLOT, 1)


async def test_live_message_goes_through_the_disk_queue(world):
    """Сломать: в on_new вызвать save_message напрямую вместо spool.store — файл не появится."""
    world.save.side_effect = ConnectionError("db is down")
    listening = asyncio.create_task(world.receivers.listen(SLOT))
    try:
        await _until(lambda: world.handlers)
        [on_new] = world.handlers
        await on_new(SimpleNamespace(message=_message(8)))
        assert [f.name for f in world.folder.iterdir()] == ["42_8.msg"]
        assert world.save.await_count == 1
    finally:
        world.drop.set()
        await listening


async def test_offline_app_returns_after_primary_session_drops(world):
    """Сломать: убрать `self.app = self.offline` в finally метода listen."""
    receivers = world.receivers
    listening = asyncio.create_task(receivers.listen(SLOT))
    try:
        await _until(lambda: "primary" in receivers.clients)
        assert receivers.app is not receivers.offline
    finally:
        world.drop.set()
        await listening
    assert receivers.app is receivers.offline and not receivers.clients
    world.client.disconnect.assert_awaited_once()
