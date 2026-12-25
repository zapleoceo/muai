"""Сквозной контракт клиента исполнителя и сервера, на синтетике (Dot, room #8830, #8862).

Настоящий клиент (`Client`) ходит в настоящий `MCPServer` с инструментами комнаты и
исполнителя поверх SQLite; транспорт заменён вызовом в процессе, текст ответа — ровно тот,
что сервер отдаёт в `CallToolResult`. Явные отказы приходят фиксированным кодом, прочие —
непрозрачной общей ошибкой без внутреннего текста."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_executor_client as oec
from executor_state import StateFile
from office_access_kit import git_repo, grant, ls_remote_via, workspace
from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_registry,
    models_room_lease,
)
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from workspace_checks import check_workspace

pytestmark = pytest.mark.asyncio
SECRET = "internal detail from a dependency"


@pytest.fixture
def server(monkeypatch):
    from mcp.server.mcpserver import MCPServer
    from vera_mcp import (
        office_access_tools,
        office_executor_tools,
        room_enrollment,
        room_instance_tools,
        session_probe,
    )

    for module in (office_access_tools, office_executor_tools, room_enrollment, room_instance_tools,
                   session_probe):
        monkeypatch.setattr(module, "client_of", lambda ctx: "claude")
    for module in (room_enrollment, room_instance_tools):  # call_tool без HTTP-запроса
        monkeypatch.setattr(module, "oauth_client_of", lambda ctx: None)
    monkeypatch.setenv(office_executor_tools.ENV, "claude")
    monkeypatch.setenv(office_access_tools.ENV, "claude")
    built = MCPServer("contract")
    for tool in (*room_instance_tools.INSTANCE_TOOLS, *office_executor_tools.EXECUTOR_TOOLS,
                 *office_access_tools.ACCESS_TOOLS):
        built.tool()(tool)
    return built


class Wire:
    """Синхронный вызов клиента → сервер в цикле теста; отказ — как его видит клиент."""

    def __init__(self, server: Any, loop: asyncio.AbstractEventLoop) -> None:
        self.server, self.loop = server, loop
        self.calls: list[str] = []
        self.refusals: list[str] = []

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        future = asyncio.run_coroutine_threadsafe(self.server.call_tool(name, arguments),
                                                  self.loop)
        try:
            result = future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001 — так SDK превращает любой отказ в текст
            self.refusals.append(str(exc))
            raise oec.ToolError(str(exc)) from None
        return result.structured_content or json.loads(result.content[0].text)


async def _client(server: Any, tmp_path: Path) -> tuple[oec.Client, Wire, StateFile]:
    wire = Wire(server, asyncio.get_running_loop())
    state = StateFile(tmp_path / "office_executor.json").__enter__()
    client = oec.Client(wire, projects=["Vera"], machine="acer", max_parallel=1, state=state)
    return client, wire, state


async def test_stale_handle_re_enrolls_through_the_normal_path(sqlite_db, server,
                                                               tmp_path) -> None:
    from vera_shared.room.lease_instances import register_instance

    client, wire, state = await _client(server, tmp_path)
    try:
        await asyncio.to_thread(client.enroll)
        old = client.instance
        await register_instance(principal="claude", resume=old)
        waited = await asyncio.to_thread(client.beat)
        assert client.instance != old and state.load() == client.instance
        assert wire.calls.count("room_instance_hello") == 3
        assert all("stale_instance:" in r for r in wire.refusals) and len(wire.refusals) == 2
        assert waited["status"] == "ready"
    finally:
        state.__exit__(None, None, None)


async def test_a_new_instance_needs_hello_and_gets_it(sqlite_db, server, tmp_path) -> None:
    from vera_shared.room.lease_instances import register_instance

    client, wire, state = await _client(server, tmp_path)
    try:
        client.instance = (await register_instance(principal="claude"))["instance"]
        await asyncio.to_thread(client.beat)
        assert wire.refusals == [wire.refusals[0]] and "hello_required:" in wire.refusals[0]
        assert "room_instance_hello" not in wire.calls and "office_hello" in wire.calls
    finally:
        state.__exit__(None, None, None)


async def test_disabled_tools_stop_without_re_enrolling(sqlite_db, server, tmp_path,
                                                        monkeypatch) -> None:
    from vera_mcp import office_executor_tools

    client, wire, state = await _client(server, tmp_path)
    try:
        await asyncio.to_thread(client.enroll)
        monkeypatch.setenv(office_executor_tools.ENV, "codex")
        with pytest.raises(oec.ToolError) as refused:
            await asyncio.to_thread(client.beat)
        assert oec.error_code(refused.value) == "tools_disabled"
        assert "codex" not in str(refused.value) and "claude" not in str(refused.value)
        assert wire.calls.count("room_instance_hello") == 1
    finally:
        state.__exit__(None, None, None)


async def test_unexpected_refusal_is_opaque_and_does_not_re_enroll(sqlite_db, server, tmp_path,
                                                                   monkeypatch) -> None:
    from vera_mcp import office_executor_tools

    async def broken(principal: str, instance: str) -> dict[str, Any]:
        raise ValueError(SECRET)

    client, wire, state = await _client(server, tmp_path)
    try:
        await asyncio.to_thread(client.enroll)
        monkeypatch.setattr(office_executor_tools.probing, "office_wait", broken)
        with pytest.raises(oec.ToolError) as refused:
            await asyncio.to_thread(client.beat)
        assert "office_wait" in str(refused.value) and SECRET not in str(refused.value)
        assert oec.error_code(refused.value) == "tool_refused"
        assert wire.calls.count("room_instance_hello") == 1
    finally:
        state.__exit__(None, None, None)


async def test_every_contract_refusal_has_a_distinct_fixed_code() -> None:
    from vera_mcp.tool_errors import REFUSALS

    codes = [text.split(":", 1)[0] for _, text in REFUSALS]
    assert len(set(codes)) == len(codes)
    assert codes[:3] == [oec.STALE_MARK, oec.NO_EXECUTOR_MARK, oec.DISABLED_MARK]
    assert codes[3:] == ["offer_lost", "not_allowed", "registration_conflict"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_v3_client_proves_own_workspace_and_rechecks_on_resume(
    sqlite_db, server, tmp_path, monkeypatch,
) -> None:
    work, origin = git_repo(tmp_path)
    monkeypatch.chdir(work)
    checks = partial(check_workspace, run=ls_remote_via(origin))
    monkeypatch.setattr(oec, "answer_access_probe", partial(oec.answer_access_probe, checks=checks))
    await grant()
    await workspace(path=str(work))
    wire = Wire(server, asyncio.get_running_loop())
    with StateFile(tmp_path / "v3.json") as state:
        client = oec.Client(
            wire, projects=["Vera"], machine="acer", max_parallel=1, state=state, account="claude",
            passport={"model": {"declared": "claude-test-3"},
                      "provider_account": {"provider": "anthropic", "label": "fixture@example.invalid"}},
            workspace_id="ws-acer",
        )
        first = await asyncio.to_thread(client.beat)
        assert (first["status"], first["workspace_access"]) == ("ready", "ok")
        assert client.instance == state.load()
        assert wire.calls == [
            "room_executor_register", "room_rules_ack", "office_hello", "office_report", "office_wait", "office_probe_result",
            "office_access_probe", "office_access_result",
        ]
        old_handle = client.instance
        executor_id = old_handle.split("~", 1)[0]
        from vera_shared.room.lease_instances import instance_profile

        info = await instance_profile("claude", old_handle)
        assert info["executor_model"] == "claude-test-3"
        assert await PgProjectAccess("main").verified(
            executor_id, info["epoch"], datetime.now(UTC),
        ) == {"vera"}
        await asyncio.to_thread(client.beat)
        assert wire.calls.count("office_access_probe") == 1
        await asyncio.to_thread(client._hello)
        assert wire.calls.count("office_report") == 1
        await asyncio.to_thread(client.enroll)
        assert client.instance != old_handle
        assert (await asyncio.to_thread(client.beat))["workspace_access"] == "ok"
        assert wire.calls.count("office_access_result") == 2
