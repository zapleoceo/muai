"""X1: новое имя диспетчера, прежнее принимается; откат старого цикла одним флагом."""
from __future__ import annotations

import asyncio
import importlib
from unittest.mock import AsyncMock, patch

from dashboard.console.inbox import delivery, worker
from vera_shared.office import dispatcher_names as names
from vera_shared.office import task_intake


def test_new_records_keep_old_name_until_switch_both_deliverable():
    assert task_intake.TRIAGE == names.DISPATCHER == "Acer_Dispatcher"
    assert {names.LEGACY_DISPATCHER, names.SERVER_DISPATCHER} <= set(delivery.PRINCIPALS)
    assert delivery.PRINCIPALS["Acer_Dispatcher"] == delivery.PRINCIPALS["Server_Dispatcher"]


def test_switch_by_setting_and_unknown_value_falls_back(monkeypatch):
    for value, expected in (("Server_Dispatcher", "Server_Dispatcher"), ("evil", "Acer_Dispatcher")):
        monkeypatch.setenv("DISPATCHER_NAME", value)
        assert expected == importlib.reload(names).DISPATCHER
    monkeypatch.delenv("DISPATCHER_NAME")
    assert importlib.reload(names).DISPATCHER == "Acer_Dispatcher"


def _run(env: dict[str, str]) -> int:
    started = []
    async def fake_legacy() -> None:
        started.append(1)
    async def fake_serve() -> None:
        return None
    with patch.dict("os.environ", env, clear=False), \
         patch.object(worker, "_legacy", fake_legacy), \
         patch.object(worker, "_watch", AsyncMock()), \
         patch("dashboard.console.inbox.server.serve", AsyncMock(side_effect=fake_serve)):
        asyncio.run(worker.loop())
    return len(started)


def test_old_batch_runs_only_after_a_rollback():
    assert _run({"INBOX_TRIAGE": "", "INBOX_LEGACY_TICK": "on"}) == 0
    assert _run({"INBOX_TRIAGE": "legacy", "INBOX_LEGACY_TICK": "on"}) == 1
    assert _run({"INBOX_TRIAGE": "legacy", "INBOX_LEGACY_TICK": "off"}) == 0
