"""Сообщение, которое не приняла база, лежит на диске и повторяется до успеха."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ingestor_telegram import message_spool
from ingestor_telegram.message_spool import MessageSpool
from telethon.tl import patched, types

pytestmark = pytest.mark.asyncio
CLIENT = SimpleNamespace(_self_id=1, _mb_entity_cache=SimpleNamespace(get=lambda _id: None))


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "unit-test-secret")
    monkeypatch.setattr(message_spool, "RETRY_FIRST_S", 0.0)


def _message(msg_id=5, text="секретный текст"):
    return patched.Message(id=msg_id, peer_id=types.PeerUser(42), message=text,
                           from_id=types.PeerUser(42), date=datetime(2026, 12, 25, tzinfo=UTC))


class Database:
    def __init__(self, fail: int = 0, poison: int | None = None):
        self.fail, self.poison, self.saved = fail, poison, []

    async def save(self, message):
        if self.fail:
            self.fail -= 1
            raise ConnectionError("db is down")
        if message.id == self.poison:
            raise ValueError("this message is bad")
        self.saved.append((message.id, message.message, message.chat_id))
        return True


async def test_failed_message_is_encrypted_on_disk_and_saved_later(tmp_path, caplog):
    db = Database(fail=2)
    spool = MessageSpool(tmp_path / "primary", CLIENT, db.save)
    assert await spool.store(_message()) is False
    [file] = (tmp_path / "primary").iterdir()
    assert "секретный" not in file.read_text("utf-8") and not spool.only_in_memory
    await spool.retry_due()
    assert db.saved == [] and file.exists()
    await spool.retry_due()
    assert db.saved == [(5, "секретный текст", 42)] and not file.exists()
    assert "секретный" not in caplog.text


async def test_restart_continues_from_disk(tmp_path):
    await MessageSpool(tmp_path, CLIENT, Database(fail=1).save).store(_message())
    db = Database()
    await MessageSpool(tmp_path, CLIENT, db.save).retry_due()
    assert db.saved == [(5, "секретный текст", 42)] and not list(tmp_path.iterdir())


async def test_one_bad_message_does_not_hold_the_others(tmp_path):
    db = Database(fail=2, poison=5)
    spool = MessageSpool(tmp_path, CLIENT, db.save)
    await spool.store(_message(5))
    await spool.store(_message(6))
    await spool.retry_due()
    assert [m[0] for m in db.saved] == [6] and len(list(tmp_path.iterdir())) == 1


async def test_disk_failure_keeps_the_message_in_memory(tmp_path):
    (tmp_path / "busy").write_text("not a folder")
    db = Database(fail=1)
    spool = MessageSpool(tmp_path / "busy", CLIENT, db.save)
    await spool.store(_message())
    assert spool.only_in_memory
    await spool.retry_due()
    assert len(db.saved) == 1 and not spool.only_in_memory


async def test_message_without_a_folder_is_saved_once(tmp_path, monkeypatch):
    """On Linux unlink inside a path that is not a folder raises NotADirectoryError even with missing_ok."""
    def refuse(self, missing_ok=False):
        raise NotADirectoryError(self)

    (tmp_path / "busy").write_text("not a folder")
    db = Database(fail=1)
    spool = MessageSpool(tmp_path / "busy", CLIENT, db.save)
    await spool.store(_message())
    monkeypatch.setattr(message_spool.Path, "unlink", refuse)
    await spool.retry_due()
    await spool.retry_due()
    assert len(db.saved) == 1 and not spool.only_in_memory


async def test_pause_grows_and_runner_wakes_up_for_a_new_message(tmp_path, monkeypatch):
    monkeypatch.setattr(message_spool, "RETRY_FIRST_S", 5.0)
    clock = [100.0]
    monkeypatch.setattr(message_spool, "monotonic", lambda: clock[0])
    spool = MessageSpool(tmp_path, CLIENT, Database(poison=5).save)
    await spool.store(_message())
    [item], dues = spool._waiting.values(), []
    for _ in range(12):
        clock[0] = item.due
        await spool.retry_due()
        dues.append(item.due - clock[0])
    assert dues[:3] == [10, 20, 40] and dues[-1] == message_spool.RETRY_MAX_S

    monkeypatch.setattr(message_spool, "RETRY_FIRST_S", 0.0)
    db = Database(fail=1)
    spool = MessageSpool(tmp_path / "next", CLIENT, db.save)
    job = asyncio.create_task(spool.run())
    await asyncio.sleep(0)
    await spool.store(_message(6))
    async with asyncio.timeout(3):
        while not db.saved:
            await asyncio.sleep(0.01)
    job.cancel()


async def test_hopeless_file_is_set_apart_with_an_error(tmp_path, monkeypatch, caplog):
    spool = MessageSpool(tmp_path, CLIENT, Database(poison=5).save)
    await spool.store(_message())
    for _ in range(message_spool.GIVE_UP_ATTEMPTS + 2):
        await spool.retry_due()
    assert (tmp_path / "42_5.msg").exists()                 # попыток много, но файл свежий
    old = message_spool.time() + message_spool.GIVE_UP_AFTER_S + 1
    monkeypatch.setattr(message_spool, "time", lambda: old)
    await spool.retry_due()
    assert (tmp_path / "stuck" / "42_5.msg").exists() and not (tmp_path / "42_5.msg").exists()
    assert not spool._waiting and "given up" in caplog.text
    assert not MessageSpool(tmp_path, CLIENT, Database().save)._waiting


async def test_long_database_outage_sets_nothing_apart(tmp_path, monkeypatch):
    tries = message_spool.GIVE_UP_ATTEMPTS * 3
    db = Database(fail=tries + 1)
    spool = MessageSpool(tmp_path, CLIENT, db.save)
    await spool.store(_message())
    old = message_spool.time() + message_spool.GIVE_UP_AFTER_S + 1
    monkeypatch.setattr(message_spool, "time", lambda: old)
    for _ in range(tries):
        await spool.retry_due()
    assert [f.name for f in tmp_path.iterdir()] == ["42_5.msg"]
    await spool.retry_due()
    assert len(db.saved) == 1 and not list(tmp_path.iterdir())


async def test_unreadable_file_is_asked_from_telegram_again(tmp_path):
    """Новая версия Telethon не разбирает старые байты. Номера чата и сообщения есть в имени файла."""
    await MessageSpool(tmp_path, CLIENT, Database(fail=1).save).store(_message())
    [file] = tmp_path.iterdir()
    file.write_text(message_spool.encrypt("AAAA"), "ascii")
    asked, answers = [], [None, _message()]

    async def get_messages(chat_id, *, ids):
        asked.append((chat_id, ids))
        return answers.pop(0)

    db = Database()
    client = SimpleNamespace(get_messages=get_messages)
    spool = MessageSpool(tmp_path, client, db.save)
    await spool.retry_due()
    assert db.saved == [] and file.exists()                 # в Telegram его нет: файл остаётся
    await spool.retry_due()
    assert asked == [(42, 5)] * 2 and len(db.saved) == 1 and not file.exists()
