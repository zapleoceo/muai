"""Коннектор GitHub `vera/github` в хабе: чтение, запись, создание и удаление по «да» владельца.

Карточка vera-hub-github-full-20261223: Duet и DOT через хаб читают diff PR muai, создают
приватный репозиторий и удаляют его только после отдельного согласия владельца на этот репозиторий.
"""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from hub_support import HUB_KEY, row
from vera_hub import upstreams
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.calls import drain_calls
from vera_hub.github_mcp import DELETE_FLAG, TOKEN_ENV, GithubConnector, main
from vera_hub.github_tools import DIFF, READ_TOOLS, WRITE_TOOLS
from vera_hub.upstream_stdio import StdioUpstream
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.secrets import seal

TOKEN = "github_pat_" + "A1b2C3d4" * 8
EMAIL = "owner@example.com"
SHA = "a" * 40
SRC = Path(__file__).resolve().parents[2] / "services" / "mcp-hub" / "src"
REPO = "/repos/zapleoceo/muai"

PR = {"number": 7, "title": "Hub: GitHub", "state": "open", "draft": False, "mergeable": True,
      "user": {"login": "duet", "email": EMAIL}, "head": {"ref": "feat/x", "sha": SHA,
      "repo": {"url": "https://api.github.com/x"}}, "base": {"ref": "master"},
      "html_url": "https://github.com/zapleoceo/muai/pull/7", "body": "text",
      "url": "https://api.github.com/repos/zapleoceo/muai/pulls/7"}
DIFF_TEXT = "diff --git a/x.py b/x.py\n+print('hi')\n"
FILE = {"type": "file", "name": "README.md", "path": "vera3/README.md", "size": 5, "sha": "b" * 40,
        "encoding": "base64", "content": base64.b64encode("Вера\n".encode()).decode(),
        "download_url": "https://raw.githubusercontent.com/zapleoceo/muai/x?token=LEAK"}
COMMIT = {"sha": SHA, "commit": {"message": "fix", "author": {"name": "D", "email": EMAIL,
                                                               "date": "2026-12-22T00:00:00Z"}}}
NEW_REPO = {"name": "vera-hub-probe", "full_name": "zapleoceo/vera-hub-probe", "private": True,
            "default_branch": "main", "owner": {"login": "zapleoceo", "email": EMAIL}}


class FakeGithub:
    def __init__(self, status: int = 200, body: Any = None,
                 headers: dict[str, str] | None = None) -> None:
        self.status, self.body, self.headers = status, body, headers or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200 or self.body is not None:
            return httpx.Response(self.status, json=self.body, headers=self.headers)
        key = (request.method, request.url.path)
        if key == ("GET", f"{REPO}/pulls/7"):
            if request.headers["accept"] == DIFF:
                return httpx.Response(200, text=DIFF_TEXT)
            return httpx.Response(200, json=PR)
        if key == ("GET", f"{REPO}/contents/vera3/README.md"):
            return httpx.Response(200, json=FILE)
        if key == ("GET", f"{REPO}/commits"):
            return httpx.Response(200, json=[COMMIT])
        if key == ("POST", "/orgs/zapleoceo/repos"):
            return httpx.Response(201, json=NEW_REPO)
        if key == ("DELETE", "/repos/zapleoceo/vera-hub-probe"):
            return httpx.Response(204)
        if key == ("PUT", f"{REPO}/pulls/7/merge"):
            return httpx.Response(200, json={"merged": True, "sha": SHA, "message": "merged"})
        return httpx.Response(404, json={"message": "Not Found"})


def connector(fake: FakeGithub, deletable: tuple[str, ...] = ()) -> GithubConnector:
    return GithubConnector(TOKEN, deletable=deletable, transport=httpx.MockTransport(fake))


async def call(conn: GithubConnector, name: str, args: dict[str, Any] | None = None) -> dict:
    reply = await conn.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": args or {}}})
    assert reply is not None
    return reply["result"]


@pytest.mark.asyncio
async def test_reads_pr_diff_and_files_without_leaks():
    fake = FakeGithub()
    conn = connector(fake)
    diff = await call(conn, "pr_diff", {"repo": "muai", "number": 7})
    pr = await call(conn, "pr_get", {"repo": "zapleoceo/muai", "number": 7})
    file = await call(conn, "file_read", {"repo": "muai", "path": "vera3/README.md"})
    commits = await call(conn, "commits_list", {"repo": "muai", "ref": "master"})
    assert diff["structuredContent"] == {"diff": DIFF_TEXT, "truncated": False}
    assert pr["structuredContent"]["head_sha"] == SHA
    assert pr["structuredContent"]["user_login"] == "duet"
    assert file["structuredContent"]["text"] == "Вера\n"
    assert commits["structuredContent"]["items"][0]["commit_author_name"] == "D"
    dumped = json.dumps([diff, pr, file, commits])
    assert EMAIL not in dumped and "api.github.com" not in dumped and "LEAK" not in dumped
    assert TOKEN not in dumped and TOKEN not in repr(conn)
    for req in fake.requests:
        assert (req.url.scheme, req.url.host) == ("https", "api.github.com")
        assert req.headers["authorization"] == f"Bearer {TOKEN}"
        assert req.headers["x-github-api-version"] == "2022-11-28"
        assert req.method == "GET"
    assert fake.requests[0].headers["accept"] == DIFF
    assert fake.requests[-1].url.params["sha"] == "master"


@pytest.mark.asyncio
async def test_create_private_repo_and_merge_checked_head():
    fake = FakeGithub()
    conn = connector(fake)
    created = await call(conn, "repo_create", {"name": "vera-hub-probe"})
    assert created["structuredContent"]["full_name"] == "zapleoceo/vera-hub-probe"
    assert json.loads(fake.requests[-1].content) == {"name": "vera-hub-probe", "private": True,
                                                    "auto_init": True}
    assert (await call(conn, "pr_merge", {"repo": "muai", "number": 7}))["isError"]  # sha обязателен
    merged = await call(conn, "pr_merge", {"repo": "muai", "number": 7, "sha": SHA})
    assert merged["structuredContent"]["merged"] is True
    assert json.loads(fake.requests[-1].content) == {"merge_method": "squash", "sha": SHA}


@pytest.mark.asyncio
async def test_write_bodies_are_built_from_checked_arguments():
    fake = FakeGithub()
    conn = connector(fake)
    await call(conn, "file_put", {"repo": "muai", "path": "docs/a b.md", "branch": "feat/x",
                                  "message": "m", "content": "привет"})
    put = fake.requests[-1]
    assert put.method == "PUT" and put.url.raw_path.decode().endswith("/contents/docs/a%20b.md")
    body = json.loads(put.content)
    assert base64.b64decode(body["content"]).decode() == "привет" and "sha" not in body
    await call(conn, "branch_create", {"repo": "muai", "branch": "feat/y", "from_sha": SHA})
    assert json.loads(fake.requests[-1].content) == {"ref": "refs/heads/feat/y", "sha": SHA}
    await call(conn, "pr_review", {"repo": "muai", "number": 7, "event": "APPROVE"})
    assert json.loads(fake.requests[-1].content) == {"event": "APPROVE"}
    assert (await call(conn, "pr_review", {"repo": "muai", "number": 7,
                                           "event": "REQUEST_CHANGES"}))["isError"]


@pytest.mark.asyncio
async def test_delete_needs_owner_flag_for_that_repo_and_exact_confirm():
    fake = FakeGithub()
    args = {"repo": "vera-hub-probe", "confirm": "zapleoceo/vera-hub-probe"}
    refused = await call(connector(fake), "repo_delete", args)
    assert refused["isError"] and DELETE_FLAG in refused["content"][0]["text"]
    other = await call(connector(fake, ("other-repo",)), "repo_delete", args)
    assert other["isError"]
    approved = connector(fake, ("vera-hub-probe",))
    wrong = await call(approved, "repo_delete", {"repo": "vera-hub-probe", "confirm": "yes"})
    assert wrong["isError"] and fake.requests == []
    done = await call(approved, "repo_delete", args)
    assert done["structuredContent"] == {"deleted": "zapleoceo/vera-hub-probe"}
    assert [(r.method, r.url.path) for r in fake.requests] == [
        ("DELETE", "/repos/zapleoceo/vera-hub-probe")]
    again = await call(approved, "repo_delete", args)  # одно «да» — одно удаление
    assert again["isError"] and len(fake.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("repo_get", {"repo": "../x"}), ("repo_get", {"repo": "other/x"}), ("repo_get", {}),
    ("file_read", {"repo": "muai", "path": "../etc/passwd"}),
    ("file_read", {"repo": "muai", "path": "a//b"}), ("file_read", {"repo": "muai", "path": "/a"}),
    ("tree_list", {"repo": "muai", "ref": "-x"}), ("tree_list", {"repo": "muai", "ref": "a..b"}),
    ("pr_get", {"repo": "muai", "number": 0}), ("pr_get", {"repo": "muai", "number": True}),
    ("pr_list", {"repo": "muai", "state": "merged"}), ("repo_get", {"repo": "muai", "x": 1}),
    ("repo_create", {"name": "x.git"}), ("repo_create", {"name": "p", "private": "no"}),
    ("branch_create", {"repo": "muai", "branch": "b", "from_sha": "master"}),
    ("ci_jobs", {"repo": "muai", "run_id": -1}), ("nope", {})])
async def test_bad_arguments_never_reach_github(name, args):
    fake = FakeGithub()
    assert (await call(connector(fake), name, args))["isError"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_errors_are_own_text_and_never_echo_token():
    forbidden = await call(connector(FakeGithub(403, {"message": "Resource not accessible"})),
                           "repo_create", {"name": "p1"})
    text = forbidden["content"][0]["text"]
    assert forbidden["isError"] and "Administration: write" in text and "not accessible" in text
    limited = await call(connector(FakeGithub(403, {"message": "x"},
                                              {"x-ratelimit-remaining": "0"})), "repos_list")
    assert "rate limit" in limited["content"][0]["text"]
    moved = await call(connector(FakeGithub(301, {"url": "x"})), "repo_get", {"repo": "muai"})
    assert "redirected" in moved["content"][0]["text"]
    echo = await call(connector(FakeGithub(422, {"message": f"bad {TOKEN}"})), "repos_list")
    assert echo["isError"] and TOKEN not in json.dumps(echo)
    no_token = GithubConnector("short", transport=httpx.MockTransport(FakeGithub()))
    assert TOKEN_ENV in (await call(no_token, "repos_list"))["content"][0]["text"]

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    conn = GithubConnector(TOKEN, transport=httpx.MockTransport(down))
    assert "did not answer" in (await call(conn, "repos_list"))["content"][0]["text"]


@pytest.mark.asyncio
async def test_tool_annotations_mark_reads_writes_and_delete():
    listed = await connector(FakeGithub()).handle({"jsonrpc": "2.0", "id": 1,
                                                   "method": "tools/list"})
    tools = {t["name"]: t["annotations"] for t in listed["result"]["tools"]}
    assert set(tools) == {t.name for t in READ_TOOLS + WRITE_TOOLS}
    assert all(tools[t.name]["readOnlyHint"] for t in READ_TOOLS)
    assert not any(tools[t.name]["readOnlyHint"] for t in WRITE_TOOLS)
    assert [n for n, a in tools.items() if a["destructiveHint"]] == ["repo_delete"]


class _InProcess:
    def __init__(self, conn: GithubConnector) -> None:
        self.conn = conn

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        reply = await self.conn.handle({"jsonrpc": "2.0", "id": 1, "method": method,
                                        "params": params})
        return reply["result"]

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_duet_and_dot_use_github_through_hub(monkeypatch):
    """`*` у Duet и DOT открывает `vera/github`; агент без права его не видит и не зовёт."""
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    fake = FakeGithub()
    monkeypatch.setattr(upstreams, "_build", lambda up, http: _InProcess(connector(fake)))
    rows = [row(1, "vera", "github", "", transport="stdio", auth_kind="env",
                auth_header=TOKEN_ENV, secret_enc=seal(TOKEN),
                command=["python", "-m", "vera_hub.github_mcp"])]
    agents = {"duet": HubAgentRow(id=1, name="claude-duet", allow=["*"]),
              "dot": HubAgentRow(id=2, name="dot", allow=["*"]),
              "video": HubAgentRow(id=3, name="probe", allow=["aib/video"])}

    async def loader():
        return rows

    async def lookup(token: str):
        return agents.get(token)

    async def touch(_id: int) -> None:
        return None

    app = build_app(Registry(loader=loader), AgentAuth(lookup, touch), background=False)
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    diff = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "vera__github__pr_diff", "arguments": {"repo": "muai", "number": 7}}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub") as c:
        seen = {}
        for token in agents:
            reply = await c.post(MCP_PATH, json=listing, headers={"Authorization": f"Bearer {token}"})
            seen[token] = {t["name"] for t in reply.json()["result"]["tools"]}
        called = (await c.post(MCP_PATH, json=diff, headers={"Authorization": "Bearer duet"})).json()
        denied = (await c.post(MCP_PATH, json=diff, headers={"Authorization": "Bearer video"})).json()
    await drain_calls()
    expected = {f"vera__github__{t.name}" for t in READ_TOOLS + WRITE_TOOLS}
    assert seen["duet"] == seen["dot"] == expected and seen["video"] == set()
    assert called["result"]["structuredContent"]["diff"] == DIFF_TEXT
    assert denied["error"]["message"].startswith("unknown tool")
    assert len(fake.requests) == 1


@pytest.mark.asyncio
async def test_stdio_process_speaks_mcp_without_token():
    boot = f"import sys; sys.path.insert(0, {str(SRC)!r}); from vera_hub.github_mcp import main; main()"
    windows = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
    client = StdioUpstream([sys.executable, "-c", boot], windows)
    try:
        tools = (await client.request("tools/list", {}))["tools"]
        assert {t["name"] for t in tools} == {t.name for t in READ_TOOLS + WRITE_TOOLS}
        result = await client.request("tools/call", {"name": "repos_list", "arguments": {}})
        assert result["isError"] and TOKEN_ENV in result["content"][0]["text"]
    finally:
        await client.close()


def test_delete_flag_is_per_repo_and_validated(monkeypatch):
    seen: list[GithubConnector] = []

    async def fake_serve(conn: GithubConnector) -> None:
        seen.append(conn)

    monkeypatch.setattr("vera_hub.github_mcp.serve", fake_serve)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    main([])
    main([DELETE_FLAG, "vera-hub-probe", DELETE_FLAG, "zapleoceo/Other"])
    assert "deletable=0" in repr(seen[0]) and "deletable=2" in repr(seen[1])
    with pytest.raises(SystemExit):
        main([DELETE_FLAG, "../muai"])
