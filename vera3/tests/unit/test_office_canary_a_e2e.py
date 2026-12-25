"""Канарейка A насквозь, на синтетике: настоящий клиент и обработчик оферов против настоящего
MCPServer (инструменты экземпляра, исполнителя и задач комнаты) поверх SQLite. Офер
канарейки → accept только при свежем маяке сессии → передача → сессия забирает аренду
своим экземпляром (rebind виден на сервере) либо, без подхвата, fenced release в open."""
from __future__ import annotations

import asyncio
import functools
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from office_e4_synthetic import (
    SyntheticAccess,
    offered,
    open_task,
    set_policy,
)
from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)

# модули scripts/ — через importlib: их секцию isort определяет по-разному локально и в CI
sessions = importlib.import_module("executor_sessions")
oec = importlib.import_module("office_executor_client")
OfferHandler = importlib.import_module("executor_offers").OfferHandler
StateFile = importlib.import_module("executor_state").StateFile

pytestmark = pytest.mark.asyncio


@pytest.fixture
def server(monkeypatch):
    from mcp.server.mcpserver import MCPServer
    from vera_mcp import (
        office_executor_tools,
        room_admission,
        room_enrollment,
        room_instance_tools,
        room_passport,
        room_task_tools,
        session_probe,
    )
    from vera_shared.office.dispatch import accept

    for module in (office_executor_tools, room_admission, room_enrollment, room_instance_tools,
                   room_passport, room_task_tools, session_probe):
        monkeypatch.setattr(module, "client_of", lambda ctx: "claude")
    for module in (room_enrollment, room_instance_tools):  # call_tool без HTTP-запроса
        monkeypatch.setattr(module, "oauth_client_of", lambda ctx: None)
    monkeypatch.setattr(accept, "office_accept",
                        functools.partial(accept.office_accept, access=SyntheticAccess()))
    monkeypatch.setenv(office_executor_tools.ENV, "claude")
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    built = MCPServer("canary-a")
    for tool in (*room_instance_tools.INSTANCE_TOOLS, *office_executor_tools.EXECUTOR_TOOLS,
                 room_task_tools.room_task_claim, room_task_tools.room_task_history,
                 room_task_tools.room_task_release):
        protected = tool.__name__.startswith("room_task") or tool.__name__ == "office_accept"
        built.tool()(room_admission.require_executor(tool) if protected else tool)
    return built


def _wire(server: Any, loop: asyncio.AbstractEventLoop):
    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from vera_shared.room.source_kind import AGENT, writing_as

        with writing_as(AGENT):
            future = asyncio.run_coroutine_threadsafe(server.call_tool(name, arguments), loop)
        try:
            result = future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001 — так SDK превращает отказ в текст
            raise oec.ToolError(str(exc)) from None
        return result.structured_content or json.loads(result.content[0].text)
    return call


async def _scenario(sqlite_db, server, tmp_path: Path, *, session_picks_up: bool):
    from vera_shared.db.models_room import RoomTaskRow

    call = _wire(server, asyncio.get_running_loop())
    root = tmp_path / "sessions"
    work = tmp_path / "work"
    await asyncio.to_thread(subprocess.run, ["git", "init", "-q", str(work)], check=True)
    taken: dict[str, Any] = {}

    def session_side(_seconds: float) -> None:
        sessions.write_beacon(sessions.Beacon("s1", str(work), ("Office",), os.getpid(),
                                              time.time()), root)
        if not session_picks_up or "handle" in taken:
            return
        task = sessions.take_task("s1", root)
        if task is None:
            return
        own = taken["registered"]
        call("room_task_claim", {"task_id": task["task_id"], "instance": own,
                                 "takeover": True})
        taken.update(handle=own, task=task)

    issued = await asyncio.to_thread(call, "room_executor_register",
                                     {"model": "session-model-1", "label": "session-s1", "session": "s1"})
    taken["registered"] = issued["instance"]
    rules = issued["rules"]
    ack = await asyncio.to_thread(call, "room_rules_ack", {
        "instance": issued["instance"], "version": rules["version"], "sha256": rules["sha256"]})
    assert ack["ok"]
    report = await asyncio.to_thread(call, "room_executor_report", {"instance": issued["instance"], "work": []})
    assert report["passport_receipt"]["recorded"]
    session_side(0)
    clock = iter(range(0, 10_000, 5))
    handler = OfferHandler(call, root=root, clock=lambda: float(next(clock)),
                           sleep=session_side)
    state = StateFile(tmp_path / "office_executor.json").__enter__()
    try:
        client = oec.Client(call, projects=["Office"], machine="acer", max_parallel=1,
                            state=state, offers=handler, account="claude",
                            passport={"model": {"declared": "agent-1"}})
        await asyncio.to_thread(client.beat)  # регистрация и проба → ready
        await set_policy(sqlite_db, ["claude"])
        await open_task(sqlite_db, "t1")
        # Allow the same setup budget as test_office_accept on busy CI runners.
        # Restore the production deadline before the real client handles the offer.
        with pytest.MonkeyPatch.context() as setup:
            setup.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
            await offered(sqlite_db, "t1")
        session_side(0)
        waited = await asyncio.to_thread(client.beat)
    finally:
        state.__exit__(None, None, None)
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
    return waited, task, taken, client


async def test_live_session_picks_the_task_up(sqlite_db, server, tmp_path) -> None:
    waited, task, taken, client = await _scenario(sqlite_db, server, tmp_path,
                                                  session_picks_up=True)
    assert waited["handled"] == ["picked_up"]
    assert taken["task"]["access_guide"]["url"].endswith("office-access-library.md#office")
    assert "office_routing_contacts" not in taken["task"]["access_guide"]
    assert task.holder_instance == taken["handle"].split("~")[0] != client.instance
    assert task.fencing_token == taken["task"]["fencing_token"] + 1


async def test_without_pickup_the_task_goes_back_to_open(sqlite_db, server, tmp_path) -> None:
    waited, task, _, _ = await _scenario(sqlite_db, server, tmp_path, session_picks_up=False)
    assert waited["handled"] == ["released_no_pickup"]
    assert (task.status, task.lease_holder) == ("open", None)
