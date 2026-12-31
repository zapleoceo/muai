from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ingestor_telegram import duet_dialogs
from telethon.tl.functions.messages import GetScheduledHistoryRequest


@pytest.mark.asyncio
async def test_history_reads_native_queue(monkeypatch):
    chat_id = -1001234567890
    date = datetime(2030, 3, 10, 9, tzinfo=UTC)
    reply = SimpleNamespace(forum_topic=True, reply_to_top_id=10, reply_to_msg_id=11)
    row = SimpleNamespace(id=40, message="test", date=date, reply_to=reply)
    client = AsyncMock(return_value=SimpleNamespace(messages=[row]))
    dialog = AsyncMock(return_value=SimpleNamespace(input_entity="peer"))
    monkeypatch.setattr(duet_dialogs, "_dialog", dialog)

    result = await duet_dialogs.scheduled(client, chat_id)

    dialog.assert_awaited_once_with(client, chat_id)
    request, = client.await_args.args
    assert isinstance(request, GetScheduledHistoryRequest)
    assert (request.peer, request.hash) == ("peer", 0)
    assert result == {
        "chat_id": chat_id, "source": "telegram_scheduled_history",
        "messages": [{"id": 40, "text": "test", "scheduled_utc": date.isoformat(),
                      "reply_to": 11, "topic_id": 10}],
    }


def test_scheduled_history_uses_existing_hub_read_permission():
    from vera_shared import telegram_duet as duet

    assert duet.OPERATIONS["scheduled"] == duet.READ
    assert "scheduled" in duet.hub_operations("dot")
    assert "scheduled" in duet.hub_operations(duet.ACTOR)
    assert "scheduled" not in duet.hub_operations(duet.EDITOR)
    assert "scheduled" not in duet.hub_operations("unknown")
