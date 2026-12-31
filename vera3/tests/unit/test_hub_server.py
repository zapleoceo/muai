"""Коннектор `vera/server` и общая роль `@developer`."""
from __future__ import annotations

import asyncio
import json
import sys

import pytest
from vera_hub.caller import AGENT_HEADER
from vera_hub.errors import UpstreamError
from vera_hub.server_mcp import READ, TOOLS, ServerConnector
from vera_shared.hub.names import (
    ROLES,
    access_level,
    allowed,
    normalize_allow,
    tool_allowed,
)
from vera_shared.room.task_fields import validate_open_fields

pytestmark = pytest.mark.asyncio


class Github:
    def __init__(self, **answers) -> None:
        self.calls, self.answers = [], answers

    async def __call__(self, tool, args, agent):
        self.calls.append((tool, args, agent))
        return self.answers.get(tool, {"started": True})


async def call(connector, name, args=None, agent="broker-codex"):
    return await connector.request("tools/call", {"name": name, "arguments": args or {}}, {AGENT_HEADER: agent})


async def test_the_developer_role_covers_work_and_nothing_personal():
    allow = normalize_allow(["@developer"])
    assert allow == ["@developer"]
    for connector in ROLES["@developer"]:
        assert allowed(allow, *connector.split("/")) and access_level(allow, connector) == "read"
    for closed in ("vera/memory", "vera/instagram", "vera/threads", "personal/telegram", "personal/google",
                   "sniffer/owner", "vera/future"):
        assert not allowed(allow, *closed.split("/"))
    assert tool_allowed(allow, "aib", "broker", "read") and not tool_allowed(allow, "aib", "broker", "call")


async def test_reading_tools_are_marked():
    listed = (await ServerConnector(Github()).request("tools/list", {}))["tools"]
    assert {t["name"] for t in listed} == set(TOOLS)
    assert {t["name"] for t in listed if t["annotations"]["readOnlyHint"]} == set(READ)


@pytest.mark.parametrize(("project", "repo"), [("muai", "muai"), ("aibroker", "AIbroker"), ("sniffer", "sniffer")])
async def test_deploy_starts_the_projects_own_workflow(project, repo):
    github = Github()
    planned = await call(ServerConnector(github), "server_deploy", {"project": project, "dry_run": True})
    assert planned["structuredContent"]["dry_run"] and not github.calls
    assert not (await call(ServerConnector(github), "server_deploy", {"project": project}))["isError"]
    assert github.calls == [("workflow_dispatch", {"repo": repo, "workflow": "deploy.yml", "ref": "master"},
                             "broker-codex")]


async def test_sim_deploy_repeats_the_last_main_run():
    runs = {"items": [{"id": 3, "event": "pull_request", "path": ".github/workflows/ci.yml"},
                      {"id": 2, "event": "push", "path": ".github/workflows/ci.yml"}]}
    github = Github(ci_runs=runs)
    assert not (await call(ServerConnector(github), "server_deploy", {"project": "sim"}))["isError"]
    assert github.calls[-1][:2] == ("ci_rerun", {"repo": "sim", "run_id": 2, "failed_only": False})


@pytest.mark.parametrize(("name", "args"), [("server_deploy", {"project": "zapleo"}), ("server_deploy", {}),
                                            ("server_logs", {"service": "x", "path": "/etc"}), ("shell", {})])
async def test_anything_else_is_refused(name, args):
    github = Github()
    assert (await call(ServerConnector(github), name, args))["isError"] and not github.calls


@pytest.mark.skipif(sys.platform == "win32", reason="unix sockets")
async def test_host_answer_is_masked_and_the_caller_is_named(tmp_path):
    seen = []

    async def host(reader, writer):
        seen.append(json.loads(await reader.readline()))
        writer.write(json.dumps({"result": {"text": "API_KEY=abcdef123456 ok"}}).encode() + b"\n")
        await writer.drain()
        writer.close()

    path = str(tmp_path / "s")
    async with await asyncio.start_unix_server(host, path):
        reply = await call(ServerConnector(Github(), path), "server_logs", {"service": "vera3-mcp"})
    assert "abcdef123456" not in json.dumps(reply)
    assert seen == [{"action": "logs", "args": {"service": "vera3-mcp"}, "caller": "broker-codex"}]


@pytest.mark.skipif(sys.platform == "win32", reason="unix sockets")
async def test_a_silent_host_service_is_an_upstream_error(tmp_path):
    with pytest.raises(UpstreamError):
        await call(ServerConnector(Github(), str(tmp_path / "none")), "server_status")


@pytest.mark.parametrize(("given", "kept"), [("Hetzner", "muai"), ("contabo", "muai"), ("SIM", "SIM")])
async def test_a_new_card_goes_to_the_repository_not_to_the_place(given, kept):
    fields = validate_open_fields("t", project=given, priority=None, auto_pickup=True, depends_on=None,
                                  next_action="do", refs=None, responsible="pm")
    assert fields["project"] == kept


async def test_the_hub_deploys_through_its_github_connector(monkeypatch):
    from types import SimpleNamespace

    from vera_hub import upstreams
    from vera_hub.server_mcp import COMMAND

    def row(ident, slug, command):
        return SimpleNamespace(id=ident, project="vera", slug=slug, transport="stdio", url="", command=command,
                               auth_kind="none", auth_header="", secret_enc=None, enabled=True, timeout_s=5,
                               max_concurrency=2, updated_at=None, health=None, health_error=None, health_at=None,
                               tool_count=0)

    seen = []

    class Neighbour:
        async def request(self, method, params, extra=None):
            seen.append((params["name"], extra[AGENT_HEADER]))
            return {"structuredContent": {"started": "deploy.yml"}, "isError": False}

        async def close(self):
            pass

    async def rows():
        return [row(1, "server", list(COMMAND)), row(2, "github", ["python"])]

    monkeypatch.setattr(upstreams, "_build", lambda up, http: Neighbour())
    registry = upstreams.Registry(rows)
    up = await registry.find("vera", "server")
    reply = await registry.call(up, "tools/call", {"name": "server_deploy", "arguments": {"project": "muai"}},
                                "claude-cloud")
    assert reply["structuredContent"]["started"] == "deploy.yml" and seen == [("workflow_dispatch", "claude-cloud")]
    await registry.close()
