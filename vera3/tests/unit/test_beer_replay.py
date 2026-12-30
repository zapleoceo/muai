"""Утилита истории по умолчанию только проверяет. Содержимое не попадает в вывод."""
from __future__ import annotations

import json
import runpy
from collections import Counter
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
