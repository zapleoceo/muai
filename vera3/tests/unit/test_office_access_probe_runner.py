"""Сквозной контракт исполнителя и сервера на синтетике: настоящий answer_access_probe
ходит в настоящий MCPServer с инструментами office_access_* поверх SQLite своим handle;
транспорт — вызов в процессе. Один прогон — с настоящим git (временный репозиторий,
ls-remote в голый origin). Отказы приходят фиксированным кодом, инструменты — по флагу."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from vera_shared.office.registry.pg_project_access import PgProjectAccess

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_access_probe as oap  # noqa: E402
from office_access_kit import (  # noqa: E402
    enrolled,
    git_repo,
    grant,
    ls_remote_via,
    workspace,
)
from workspace_checks import CheckResult, check_workspace  # noqa: E402

pytestmark = pytest.mark.asyncio
HEAD = "b" * 40


@pytest.fixture
def server(monkeypatch):
    from mcp.server.mcpserver import MCPServer
    from vera_mcp import office_access_tools

    monkeypatch.setattr(office_access_tools, "client_of", lambda ctx: "claude")
    monkeypatch.setenv(office_access_tools.ENV, "claude")
    built = MCPServer("contract")
    for tool in office_access_tools.ACCESS_TOOLS:
        built.tool()(tool)
    return built


class Wire:
    def __init__(self, server: Any, loop: asyncio.AbstractEventLoop) -> None:
        self.server, self.loop, self.calls = server, loop, []

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        future = asyncio.run_coroutine_threadsafe(self.server.call_tool(name, arguments),
                                                  self.loop)
        try:
            result = future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001 — так SDK превращает любой отказ в текст
            raise oap.ToolError(str(exc)) from None
        return result.structured_content or json.loads(result.content[0].text)


def passing(workdir: Path, root: Path, repo: str) -> CheckResult:
    return CheckResult("ok", HEAD, HEAD)


async def probe(server: Any, handle: str, *, workspace_id: str = "ws-acer",
                checks: oap.Checks = passing, workdir: Path | None = None
                ) -> tuple[str, list[str]]:
    wire = Wire(server, asyncio.get_running_loop())
    outcome = await asyncio.to_thread(oap.answer_access_probe, wire, handle, workspace_id,
                                      "Vera", workdir=workdir, checks=checks)
    return outcome, wire.calls


async def test_the_runner_proves_access_for_its_own_instance(sqlite_db, server) -> None:
    executor_id, handle = await enrolled()
    await grant()
    await workspace()
    outcome, calls = await probe(server, handle)
    assert outcome == "ok" and calls == ["office_access_probe", "office_access_result"]
    from vera_shared.db.models_office_access import OfficeAccessResultRow
    async with sqlite_db() as s:
        row = await s.get(OfficeAccessResultRow, ("main", executor_id, "muai"))
    assert row.evidence == {"head": HEAD, "remote_head": HEAD}
    assert await PgProjectAccess("main").verified(executor_id, row.epoch,
                                                  datetime.now(UTC)) == {"muai"}


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_real_git_checks_in_the_bound_workspace(sqlite_db, server, tmp_path) -> None:
    work, origin = git_repo(tmp_path)
    executor_id, handle = await enrolled()
    await grant()
    await workspace(path=str(work))
    await workspace("ws-elsewhere", path=str(tmp_path / "elsewhere"), repo="zapleoceo/muai")

    def real(workdir: Path, root: Path, repo: str) -> CheckResult:
        return check_workspace(workdir, root, repo, run=ls_remote_via(origin))

    assert (await probe(server, handle, checks=real, workdir=work))[0] == "ok"
    outcome, calls = await probe(server, handle, workspace_id="ws-elsewhere", checks=real,
                                 workdir=work)
    assert outcome == "wrong_toplevel" and calls == ["office_access_probe"]


async def test_refusals_arrive_as_fixed_codes(sqlite_db, server, monkeypatch) -> None:
    _, handle = await enrolled()
    await grant()
    await workspace()
    assert (await probe(server, handle, workspace_id="ws-nope"))[0] == \
        "access_rejected:out_of_scope"
    assert (await probe(server, "li_x~stale"))[0] == "stale_instance"
    failed = await probe(server, handle, checks=lambda w, r, repo: CheckResult("wrong_remote"))
    assert failed == ("wrong_remote", ["office_access_probe"])
    from vera_mcp import office_access_tools
    monkeypatch.setenv(office_access_tools.ENV, "codex")
    assert (await probe(server, handle))[0] == "tools_disabled"


async def test_the_runner_knows_the_same_shared_keys_as_the_server() -> None:
    from vera_shared.office.routing import project_key

    assert project_key._SAME_ACCESS == oap.SAME_ACCESS


async def test_a_binding_for_something_else_is_not_answered(tmp_path) -> None:
    calls: list[str] = []

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calls.append(name)
        return {"nonce": "n" * 32, "path": str(tmp_path), "binding": {
            "workspace_id": "ws-other", "project_key": "muai", "room": "main", "repo": "a/b"}}

    assert oap.answer_access_probe(call, "li~s", "ws-acer", "Vera", checks=passing) == \
        "server_binding_mismatch"
    assert calls == ["office_access_probe"]
    with pytest.raises(ValueError, match="ttl_s"):
        oap.answer_access_probe(call, "li~s", "ws-acer", "Vera", ttl_s=3601)
    assert oap.error_code(oap.ToolError("x access_rejected:stale_binding")) == \
        "access_rejected:stale_binding"
    assert oap.error_code(oap.ToolError("Error executing tool x")) == "tool_refused"
    assert oap.error_code(TimeoutError("secret detail")) == "transport_error"


async def test_probe_only_mode_never_resumes_or_waits_for_offers(monkeypatch):
    monkeypatch.setattr(oap.platform, "node", lambda: "machine")
    calls = []

    def call(name, args):
        calls.append(name)
        assert args["instance"] == "fixture"
        assert args["session"] == "approved" and args["machine"] == "machine"
        assert args["projects_available"] == ["vera"]
        return {"account_checked": True, "status": "enrolling"}

    def access(transport, instance, workspace_id, project, **kwargs):
        assert transport is call and (instance, workspace_id, project) == ("fixture", "ws", "vera")
        calls.append("access")
        return "ok"

    monkeypatch.setattr(oap, "answer_access_probe", access)
    result = oap.probe_registered_workspace(call, "fixture", "ws", "vera", principal="dot",
                                            session="approved", runtime="codex")
    assert result == "ok" and calls == ["office_hello", "access"]
