"""Строковые признаки клиента исполнителя совпадают с реальными ошибками сервера.

Клиент решает «новый экземпляр / повторный hello / выход» по тексту ошибки инструмента;
пока у сервера нет машинного кода ошибки, этот тест держит признаки и сервер вместе
(Dot, room #8830)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_executor_client as oec  # noqa: E402
from vera_shared.db import (  # noqa: F401, E402 — таблицы для sqlite_db
    models_office_registry,
    models_room_lease,
)

pytestmark = pytest.mark.asyncio


async def test_stale_handle_error_carries_the_client_mark(sqlite_db) -> None:
    from vera_shared.office.registry import probing
    from vera_shared.room.lease_instances import StaleInstance, register_instance

    issued = await register_instance(principal="claude")
    await register_instance(principal="claude", resume=issued["instance"])
    with pytest.raises(StaleInstance) as stale:
        await probing.office_wait("claude", issued["instance"])
    assert oec.STALE_MARK in str(stale.value)
    assert oec.error_code(oec.ToolError(str(stale.value))) == "stale_instance"


async def test_missing_executor_error_carries_the_client_mark(sqlite_db) -> None:
    from vera_shared.office.registry import probing
    from vera_shared.room.lease_instances import register_instance

    issued = await register_instance(principal="claude")
    with pytest.raises(ValueError) as missing:
        await probing.office_wait("claude", issued["instance"])
    assert oec.NO_EXECUTOR_MARK in str(missing.value)


async def test_disabled_tools_error_maps_to_tools_disabled(monkeypatch) -> None:
    from vera_mcp import office_executor_tools as tools
    from vera_mcp.auth import CLIENT_SCOPE_KEY

    monkeypatch.setenv(tools.ENV, "codex")
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={CLIENT_SCOPE_KEY: "claude"})))
    with pytest.raises(PermissionError) as refused:
        await tools.office_wait(ctx, "li_x~s")
    assert oec.error_code(oec.ToolError(str(refused.value))) == "tools_disabled"
