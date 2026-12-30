"""Утилита истории по умолчанию только проверяет. Содержимое не попадает в вывод."""
from __future__ import annotations

import json
import runpy
from collections import Counter
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from vera_shared.db import engine
from vera_shared.knowledge import beer_replay

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "beer_ai_memory.py"
ARGS = ["--chat-id", "-1000000012345", "--through-id", "200", "--expect", "107"]


@pytest.mark.asyncio
async def test_cli_requires_explicit_apply_and_does_not_print_parameters(monkeypatch, capsys) -> None:
    worker = AsyncMock(return_value=Counter(selected=107))
    monkeypatch.setattr(beer_replay, "replay", worker)
    monkeypatch.setattr(engine, "close_engine", AsyncMock())
    main = runpy.run_path(str(SCRIPT))["main"]
    assert await main(ARGS) == 0
    worker.assert_awaited_once_with(-1000000012345, 200, 107, apply=False)
    assert json.loads(capsys.readouterr().out) == {"apply": False, "selected": 107}
    worker.side_effect = RuntimeError("sensitive event payload")
    assert await main([*ARGS, "--apply"]) == 1
    worker.assert_awaited_with(-1000000012345, 200, 107, apply=True)
    assert capsys.readouterr().err == "RuntimeError\n"


@pytest.mark.asyncio
async def test_reject_invalid_bounds_before_connecting(monkeypatch) -> None:
    monkeypatch.setattr(beer_replay, "get_session", lambda: pytest.fail("unexpected database access"))
    for args in [(123, 1, 1), (-123, 1, 1), (-1000000012345, 0, 1), (-1000000012345, 1, 201)]:
        with pytest.raises(beer_replay.Refused, match="invalid_scope"):
            await beer_replay.replay(*args, apply=True)


@pytest.mark.parametrize("stored_chat", [-1000000012345, 12345])
def test_confirmed_group_accepts_full_and_short_chat_keys(stored_chat: int) -> None:
    view = beer_replay.EventView(
        row_id=1, source="telegram", account=beer_replay.ACCOUNT,
        event_id=f"tg:{stored_chat}:7", status="done", occurred_at=datetime(2026, 12, 30),
        metadata={"chat_id": stored_chat, "is_supergroup": True, "msg_id": 7},
    )
    assert not beer_replay._excluded(view, -1000000012345)


@pytest.mark.parametrize("stored_chat", [12346, -12345, 1000000012345, "12345", None, True])
def test_other_chat_forms_remain_excluded(stored_chat: object) -> None:
    view = beer_replay.EventView(
        row_id=1, source="telegram", account=beer_replay.ACCOUNT,
        event_id=f"tg:{stored_chat}:7", status="done", occurred_at=datetime(2026, 12, 30),
        metadata={"chat_id": stored_chat, "is_supergroup": True, "msg_id": 7},
    )
    assert beer_replay._excluded(view, -1000000012345)


@pytest.mark.parametrize("metadata,triage", [
    ({"is_supergroup": False}, {}),
    ({"chat_type": "private"}, {}),
    ({"telegram_slot": "second"}, {}),
    ({"msg_id": 0}, {}),
    ({"msg_id": True}, {}),
    ({"reply_to_msg_id": 1}, {}),
    ({"external_reply": True}, {}),
    ({"in_thread": True}, {}),
    ({"in_reply_to": 1}, {}),
    ({}, {beer_replay.WORK_MEMORY: True}),
])
def test_short_chat_key_keeps_protection_filters(metadata: dict, triage: dict) -> None:
    view = beer_replay.EventView(
        row_id=1, source="telegram", account=beer_replay.ACCOUNT,
        event_id="tg:12345:7", status="done", occurred_at=datetime(2026, 12, 30),
        metadata={"chat_id": 12345, "is_supergroup": True, "msg_id": 7, **metadata},
        triage=triage,
    )
    assert beer_replay._excluded(view, -1000000012345)
