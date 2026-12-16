"""One era of a Room executor on an isolated database and local Git origin."""
from __future__ import annotations

import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_mcp_room_auth import _auth, _open_client, _rpc, _tool_names
from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
from vera_shared.office.dispatch.wiring import shadow_router
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    register_workspace,
)
from vera_shared.office.registry.directory import PgExecutorDirectory
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.routing.grants_service import set_project_grants

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from office_access_kit import REPO, git_repo, ls_remote_via  # noqa: E402
from workspace_checks import check_workspace  # noqa: E402


def test_access_probe_defaults_to_disabled_for_mcp_only():
    compose = (Path(__file__).resolve().parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    assert compose.count("      OFFICE_ACCESS_TOOLS:") == 1
    assert "      OFFICE_ACCESS_TOOLS: ${OFFICE_ACCESS_TOOLS:-}" in compose.split("  mcp:", 1)[1].split("  mcp-hub:", 1)[0]


@pytest.mark.asyncio
async def test_real_probe_does_not_route_another_granted_project(monkeypatch, tmp_path, sqlite_db):
    token = secrets.token_urlsafe(36)
    monkeypatch.setenv("ROOM_TOKENS", "dot:" + token)
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", "dot")
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "dot:primary")
    monkeypatch.delenv("OFFICE_ACCESS_TOOLS", raising=False)
    async with _open_client() as client:
        assert "office_access_probe" not in await _tool_names(client, token)
    monkeypatch.setenv("OFFICE_ACCESS_TOOLS", "dot")
    work, origin = git_repo(tmp_path)
    machine = "test-machine"
    for project in ("vera", "another"):
        await set_project_grants(room="main", project=project, principals=["dot"],
                                 changed_by="fixture", reason="test")
    await register_workspace(WorkspaceGrant("fixture", "main", "vera", REPO, "dot", machine, str(work)),
                             by="fixture", reason="test")
    async with _open_client() as client:
        async def tool(name, **args):
            req = _rpc("tools/call", {"name": name, "arguments": args})
            result = (await client.post("/mcp", json=req, headers=_auth(token))).json()["result"]
            assert not result.get("isError"), name
            return result["structuredContent"]

        registered = await tool("room_executor_register", model="fixture-1")
        handle, rules = registered["instance"], registered["rules"]
        ack = await tool("room_rules_ack", instance=handle, version=rules["version"], sha256=rules["sha256"])
        assert ack["ok"]
        await tool("office_hello", instance=handle, machine=machine, runtime="fixture",
                   account="dot", registration_version=2, projects_available=["vera", "another"])
        challenge = (await tool("office_wait", instance=handle))["probes"][0]
        ready = await tool("office_probe_result", instance=handle, probe_id=challenge["probe_id"],
                           answer=challenge["challenge"])
        assert ready["passed"]
        directory = PgExecutorDirectory(access=PgProjectAccess("main"))
        assert not (await directory.snapshots(datetime.now(UTC)))[0].projects_available
        probe = await tool("office_access_probe", instance=handle, workspace_id="fixture", project="vera")
        checked = check_workspace(work, Path(probe["path"]), REPO, run=ls_remote_via(origin))
        assert checked.ok and checked.head and checked.remote_head
        await tool("office_access_result", instance=handle, nonce=probe["nonce"], binding=probe["binding"],
                   head=checked.head, remote_head=checked.remote_head)
        now = datetime.now(UTC)
        views = await directory.snapshots(now)
        assert len(views) == 1 and views[0].projects_available == {"vera"}
        assert views[0].executor_id == registered["instance_id"]
        async with sqlite_db() as database:
            database.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                              conditions={}, active=True, changed_by="fixture", reason="test"))
            await database.commit()
        for project, expected in (("vera", "ranked"), ("another", "none_eligible")):
            ctx = RouteContext("main", "fixture", project, "default", 1)
            assert (await shadow_router().decide(ctx, now)).reason == "none_eligible"
            decision = await shadow_router(directory=directory).decide(ctx, now)
            assert decision.reason == expected
            if expected == "ranked":
                assert decision.executor_ids == (registered["instance_id"],)
        await tool("room_executor_register", model="fixture-1", resume=handle)
        assert not await directory.snapshots(datetime.now(UTC))

