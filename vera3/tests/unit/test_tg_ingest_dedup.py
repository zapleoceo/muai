"""ingestor_telegram: живой юзербот и бэкфилл пишут через общий insert_events.

Раньше оба делали check-then-insert (SELECT, потом add) — та же гонка, от
которой шлюз лечили через ON CONFLICT. Live и backfill ходят параллельно по
одним и тем же сообщениям, поэтому дедуп обязан быть атомарным.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")
os.environ.setdefault("TELEGRAM_PHONE", "+10000000000")

from sqlalchemy import func, select  # noqa: E402
from telethon.errors import ChannelPrivateError, NotFoundError  # noqa: E402
from vera_shared.db.models import EventRow  # noqa: E402

DATE = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


class User(SimpleNamespace):
    pass


def _msg(msg_id: int, chat, sender, text: str = "привет"):
    return SimpleNamespace(
        id=msg_id, message=text, text=text, date=DATE,
        get_chat=AsyncMock(return_value=chat),
        get_sender=AsyncMock(return_value=sender),
    )


async def _rows() -> list[EventRow]:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        return list((await s.execute(select(EventRow))).scalars())


async def _count() -> int:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        return (await s.execute(select(func.count()).select_from(EventRow))).scalar_one()


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_userbot_repeat_message_inserted_once_and_graph_synced_once():
    from ingestor_telegram import message_save as userbot

    me = User(id=1, first_name="Дима", last_name=None, username="me")
    peer = User(id=2, first_name="Аня", last_name=None, username="anya")
    chat = User(id=2, first_name="Аня", username="anya")
    client = SimpleNamespace(get_me=AsyncMock(return_value=me))

    with patch.object(userbot, "own_message_count", AsyncMock(return_value=3)), \
         patch.object(userbot, "min_own_messages", AsyncMock(return_value=1)), \
         patch.object(userbot, "sync_message_entities", AsyncMock()) as sync:
        msg = _msg(7, chat, peer)
        msg.reply_to = SimpleNamespace(reply_to_msg_id=5)
        await userbot.save_message(client, msg)
        await userbot.save_message(client, _msg(7, chat, peer))

    rows = await _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.source_event_id == "tg:2:7"
    assert row.metadata_["reply_to_msg_id"] == 5
    assert row.account == "userbot"
    assert row.triage_status == "pending"
    assert row.metadata_["author_role"] == "counterparty"
    assert row.content_text.startswith("Author: @anya [counterparty]")
    sync.assert_awaited_once()


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_backfill_dialog_counts_only_new_rows():
    from ingestor_telegram import backfill

    me = User(id=1, first_name="Дима", last_name=None, username="me")
    peer = User(id=2, first_name="Аня", last_name=None, username="anya")
    dialog = SimpleNamespace(id=2, title="Аня", entity=User(megagroup=False))
    msgs = [_msg(i, dialog, peer) for i in (1, 2, 3)]
    msgs[1].reply_to = SimpleNamespace(reply_to_msg_id=1)
    msgs[2].reply_to = SimpleNamespace(reply_to_msg_id=1, reply_to_peer_id=object())

    async def _iter(*_a, **_kw):
        for m in msgs:
            yield m

    client = SimpleNamespace(iter_messages=_iter)
    cutoff = datetime(2026, 10, 1)

    with patch.object(backfill, "own_message_count", AsyncMock(return_value=0)):
        first = await backfill.backfill_dialog(client, dialog, cutoff, me, 1)
        second = await backfill.backfill_dialog(client, dialog, cutoff, me, 1)

    assert (first, second) == (3, 0)
    assert await _count() == 3
    meta = {row.metadata_["msg_id"]: row.metadata_ for row in await _rows()}
    assert meta[2]["reply_to_msg_id"] == 1
    assert meta[3]["external_reply"] and "reply_to_msg_id" not in meta[3]


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_backfill_dialog_keeps_messages_read_before_failure():
    from ingestor_telegram import backfill

    me = User(id=1, first_name="Дима", last_name=None, username="me")
    peer = User(id=2, first_name="Аня", last_name=None, username="anya")
    dialog = SimpleNamespace(id=2, title="Аня", entity=User(megagroup=False))

    async def _iter(*_a, **_kw):
        yield _msg(1, dialog, peer)
        raise ConnectionError("flood")

    client = SimpleNamespace(iter_messages=_iter)

    with patch.object(backfill, "own_message_count", AsyncMock(return_value=0)):
        inserted = await backfill.backfill_dialog(
            client, dialog, datetime(2026, 10, 1), me, 1)

    assert inserted == 1
    assert await _count() == 1


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
@pytest.mark.parametrize("kind, marked", [("Chat", -27), ("Channel", -1000000000027)])
async def test_live_group_and_backfill_use_same_peer(kind, marked):
    from ingestor_telegram import backfill
    from ingestor_telegram import message_save as userbot

    me = User(id=1, first_name="Self", last_name=None, username="me")
    author = User(id=3, first_name="Other", last_name=None, username="other")
    chat = type(kind, (SimpleNamespace,), {})(id=27, title="Room", megagroup=True)
    msg = _msg(71, chat, author)
    dialog = SimpleNamespace(id=marked, title="Room", entity=chat)

    async def messages(*_a, **_kw):
        yield msg

    client = SimpleNamespace(iter_messages=messages, get_me=AsyncMock(return_value=me))
    with (patch.object(userbot, "sync_message_entities", AsyncMock()),
          patch.object(userbot, "own_message_count", AsyncMock(return_value=0)) as count,
          patch.object(backfill, "own_message_count", AsyncMock(return_value=0))):
        await userbot.save_message(client, msg)
        count.assert_awaited_once_with(marked)
        await backfill.backfill_dialog(client, dialog, datetime(2026, 10, 1), me, 1)
    [row] = await _rows()
    assert row.source_event_id == f"tg:{marked}:71"
    assert row.metadata_["chat_id"] == marked


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_unresolved_sender_is_saved_and_unresolved_chat_is_reported():
    """Раньше любая ошибка get_chat/get_sender молча выбрасывала сообщение."""
    from ingestor_telegram import message_save as userbot

    chat = User(id=2, first_name="Аня", username="anya")
    msg = _msg(9, chat, None)
    msg.get_sender.side_effect = ValueError("no input entity")
    with patch.object(userbot, "sync_message_entities", AsyncMock()):
        assert await userbot.save_message(SimpleNamespace(), msg, me_id=1) is True
        assert await userbot.save_message(SimpleNamespace(), msg, me_id=1) is False
        lost = _msg(10, chat, None)
        lost.get_chat.side_effect = ConnectionError
        with pytest.raises(ConnectionError):
            await userbot.save_message(SimpleNamespace(), lost, me_id=1)
    [row] = await _rows()
    assert row.source_event_id == "tg:2:9" and "(unknown)" in row.content_text


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [ChannelPrivateError(None), NotFoundError(None, "PEER_NOT_FOUND", 404)],
                         ids=lambda e: type(e).__name__)
async def test_hidden_sender_costs_only_the_name(refusal):
    """Отказ назвать отправителя не повод терять сообщение. Сбой самого Telegram — повод повторить."""
    from ingestor_telegram import message_save as userbot
    from telethon.errors import ServerError

    client = SimpleNamespace(get_me=AsyncMock(return_value=User(id=1)))
    chat = User(id=2, first_name="Группа", username=None)
    with patch.object(userbot, "own_message_count", AsyncMock(return_value=3)), \
         patch.object(userbot, "min_own_messages", AsyncMock(return_value=1)), \
         patch.object(userbot, "sync_message_entities", AsyncMock()):
        msg = _msg(7, chat, None)
        msg.get_sender = AsyncMock(side_effect=ServerError(None, "INTERNAL", 500))
        with pytest.raises(ServerError):
            await userbot.save_message(client, msg)
        msg.get_sender = AsyncMock(side_effect=refusal)
        assert await userbot.save_message(client, msg)
        codes = _msg(8, chat, None, "Login code: 12345")
        codes.sender_id = 777000
        codes.get_sender = msg.get_sender
        assert not await userbot.save_message(client, codes)
    [row] = await _rows()
    assert "(unknown)" in row.content_text and "привет" in row.content_text
