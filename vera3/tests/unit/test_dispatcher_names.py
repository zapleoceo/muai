"""X1: новое имя диспетчера, прежнее принимается; откат старого цикла одним флагом."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from dashboard.console.inbox import delivery, worker
from vera_shared.office import dispatcher_names as names
from vera_shared.office import task_intake


def test_new_records_use_new_name_old_still_deliverable():
    assert task_intake.TRIAGE == names.DISPATCHER == "Server_Dispatcher"
    assert {names.DISPATCHER, names.LEGACY_DISPATCHER} <= set(delivery.PRINCIPALS)
    assert delivery.PRINCIPALS["Acer_Dispatcher"] == delivery.PRINCIPALS["Server_Dispatcher"]


def _run(env: dict[str, str]) -> int:
    started = []
    async def fake_legacy() -> None:
        started.append(1)
    async def fake_serve() -> None:
        return None
    with patch.dict("os.environ", env, clear=False), \
         patch.object(worker, "_legacy", fake_legacy), \
         patch("dashboard.console.inbox.server.serve", AsyncMock(side_effect=fake_serve)):
        asyncio.run(worker.loop())
    return len(started)


def test_legacy_tick_on_by_default_and_off_by_one_flag():
    assert _run({"INBOX_LEGACY_TICK": "on"}) == 1
    assert _run({"INBOX_LEGACY_TICK": "off"}) == 0
