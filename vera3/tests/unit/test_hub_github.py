"""Коннектор GitHub `vera/github` в хабе: токен, ошибки, удаление по «да» владельца, путь через хаб.

Инструменты по темам — `test_hub_github_tools.py`, записи и слияние — `test_hub_github_writes.py`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from hub_github_support import (
    EMAIL,
    MUAI,
    REPO,
    SHA,
    TOKEN,
    FakeGithub,
    call,
    connector,
    refused,
)
from hub_support import HUB_KEY, row
from vera_hub import github_mcp, upstreams
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.calls import drain_calls
from vera_hub.github_mcp import (
    DELETE_FLAG,
    TOKEN_ENV,
    GithubConnector,
    encode_line,
    main,
)
from vera_hub.github_pr_tools import DIFF
from vera_hub.github_tools import READ_TOOLS, WRITE_TOOLS
from vera_hub.upstream_stdio import StdioUpstream
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.secrets import seal

SRC = Path(__file__).resolve().parents[2] / "services" / "mcp-hub" / "src"
PROBE = "/repos/zapleoceo/vera-hub-probe"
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


def _pr(request: httpx.Request) -> httpx.Response:
    if request.headers["accept"] == DIFF:
        return httpx.Response(200, text=DIFF_TEXT)
    return httpx.Response(200, json=PR)


READS = {("GET", f"{REPO}/pulls/7"): _pr, ("GET", f"{REPO}/contents/vera3/README.md"): FILE,
         ("GET", f"{REPO}/commits"): [COMMIT], ("GET", "/user/repos"): [MUAI]}


@pytest.mark.asyncio
async def test_reads_pr_diff_and_files_without_leaks():
    fake = FakeGithub(READS)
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
async def test_delete_needs_owner_flag_for_that_repo_and_exact_confirm():
    fake = FakeGithub({("DELETE", PROBE): (204, None)})
    args = {"repo": "vera-hub-probe", "confirm": "zapleoceo/vera-hub-probe"}
    assert f"{DELETE_FLAG}=vera-hub-probe" in await refused(fake, "repo_delete", args)
    other = await call(connector(fake, ("other-repo",)), "repo_delete", args)
    assert other["isError"]
    approved = connector(fake, ("vera-hub-probe",))
    wrong = await call(approved, "repo_delete", {"repo": "vera-hub-probe", "confirm": "yes"})
    assert wrong["isError"] and fake.requests == []
    done = await call(approved, "repo_delete", args)
    assert done["structuredContent"] == {"deleted": "zapleoceo/vera-hub-probe"}
    assert fake.sent() == [("DELETE", PROBE)]
    again = await call(approved, "repo_delete", args)  # одно «да» — одно удаление
    assert again["isError"] and len(fake.requests) == 1


@pytest.mark.asyncio
async def test_failed_delete_keeps_the_owner_yes():
    fake = FakeGithub({("DELETE", PROBE): (403, {"message": "no"})})
    conn = connector(fake, ("vera-hub-probe",))
    args = {"repo": "vera-hub-probe", "confirm": "zapleoceo/vera-hub-probe"}
    assert "Administration: write" in (await call(conn, "repo_delete", args))["content"][0]["text"]
    fake.routes[("DELETE", PROBE)] = (204, None)
    assert not (await call(conn, "repo_delete", args))["isError"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("repo_get", {"repo": "../x"}), ("repo_get", {"repo": "other/x"}), ("repo_get", {}),
    ("file_read", {"repo": "muai", "path": "../etc/passwd"}),
    ("file_read", {"repo": "muai", "path": "a//b"}), ("file_read", {"repo": "muai", "path": "/a"}),
    ("file_read", {"repo": "muai", "path": "a", "offset": -1}),
    ("tree_list", {"repo": "muai", "ref": "-x"}), ("tree_list", {"repo": "muai", "ref": "a..b"}),
    ("pr_get", {"repo": "muai", "number": 0}), ("pr_get", {"repo": "muai", "number": True}),
    ("pr_list", {"repo": "muai", "state": "merged"}), ("repo_get", {"repo": "muai", "x": 1}),
    ("pr_edit", {"repo": "muai", "number": 1}), ("issue_edit", {"repo": "muai", "number": 1}),
    ("issue_edit", {"repo": "muai", "number": 1, "state_reason": "completed"}),
    ("issue_create", {"repo": "muai", "title": "t", "labels": ["a,b"]}),
    ("repo_create", {"name": "x.git"}), ("repo_create", {"name": "p", "private": "no"}),
    ("branch_create", {"repo": "muai", "branch": "b", "from_sha": "master"}),
    ("code_search", {"query": "token user:someone"}), ("code_search", {"query": "x -Repo:a/b"}),
    ("workflow_dispatch", {"repo": "muai", "workflow": "../x.yml", "ref": "master"}),
    ("workflow_dispatch", {"repo": "muai", "workflow": "x.yml", "ref": "m", "inputs": {"a": 1}}),
    ("issue_comment", {"repo": "muai", "number": 1, "body": "\ud800"}),
    ("ci_jobs", {"repo": "muai", "run_id": -1}), ("nope", {})])
async def test_bad_arguments_never_reach_github(name, args):
    fake = FakeGithub()
    assert "Connector error" not in await refused(fake, name, args)
    assert fake.requests == []


@pytest.mark.asyncio
async def test_errors_are_own_text_and_never_echo_token():
    create = {"repo": "muai", "title": "t"}
    text = await refused(FakeGithub(always=(403, {"message": "Resource not accessible"})),
                         "issue_create", create)
    assert "Issues: write" in text and "not accessible" in text
    limited = FakeGithub(always=(403, {"message": "x"}, {"x-ratelimit-remaining": "0"}))
    assert "rate limit" in await refused(limited, "repos_list")
    slowed = FakeGithub(always=(403, {"message": "x"}, {"retry-after": "60"}))
    assert "rate limit" in await refused(slowed, "repos_list")
    moved = FakeGithub(always=(301, {"url": "x"}))
    assert "redirected" in await refused(moved, "repo_get", {"repo": "muai"})
    assert len(moved.requests) == 1
    invalid = FakeGithub(always=(422, {"message": "bad", "errors": [{"code": "missing"}, "text"]}))
    assert '"problems":["missing","text"]' in await refused(invalid, "issue_create", create)
    echo = FakeGithub(always=(422, {"message": f"bad {TOKEN}"}))
    assert TOKEN not in await refused(echo, "repos_list")

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {TOKEN}")

    read = await refused(FakeGithub(always=down), "repos_list")
    assert "did not answer" in read and "applied" not in read and TOKEN not in read
    assert "may have been applied" in await refused(FakeGithub(always=down), "issue_create", create)


@pytest.mark.asyncio
async def test_missing_and_malformed_token_are_told_apart():
    transport = httpx.MockTransport(FakeGithub(READS))
    missing = await call(GithubConnector("", transport=transport), "repos_list")
    broken = await call(GithubConnector("ghp bad token", transport=transport), "repos_list")
    assert f"{TOKEN_ENV} is not set" in missing["content"][0]["text"]
    assert "does not look like" in broken["content"][0]["text"]
    assert "ghp" not in broken["content"][0]["text"]
    dotted = GithubConnector("ghs_" + "a.b-" * 60, transport=transport)
    assert not (await call(dotted, "repos_list"))["isError"]


@pytest.mark.asyncio
async def test_unexpected_failure_slow_github_and_huge_answer_still_get_a_reply(monkeypatch):
    def broken(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"secret {TOKEN}")

    text = await refused(FakeGithub(always=broken), "repos_list")
    assert "Connector error: RuntimeError" in text and TOKEN not in text
    monkeypatch.setattr(github_mcp, "MAX_RESULT", 10)
    assert "too large" in await refused(FakeGithub(READS), "repos_list")
    monkeypatch.setattr(github_mcp, "DEADLINE_S", 0.05)

    async def stuck(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200)

    slow = await refused(FakeGithub(always=stuck), "issue_comment",
                         {"repo": "muai", "number": 1, "body": "x"})
    assert "too long" in slow and "may have been applied" in slow


def test_broken_unicode_from_github_does_not_break_the_line():
    assert json.loads(encode_line({"text": "Вера \ud800"})) == {"text": "Вера ?"}


@pytest.mark.asyncio
async def test_tool_annotations_mark_reads_writes_and_destructive():
    listed = await connector(FakeGithub()).handle({"jsonrpc": "2.0", "id": 1,
                                                   "method": "tools/list"})
    tools = {t["name"]: t["annotations"] for t in listed["result"]["tools"]}
    assert len(tools) == len(READ_TOOLS + WRITE_TOOLS)
    assert all(tools[t.name]["readOnlyHint"] for t in READ_TOOLS)
    assert not any(tools[t.name]["readOnlyHint"] for t in WRITE_TOOLS)
    assert {n for n, a in tools.items() if a["destructiveHint"]} == {
        "repo_delete", "branch_delete", "file_put", "file_delete", "commit_files", "pr_merge",
        "ci_rerun", "workflow_dispatch"}
    assert [t.name for t in WRITE_TOOLS if t.owner_gate] == ["repo_delete"]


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
    fake = FakeGithub(READS)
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
    shared = Path(__file__).resolve().parents[2] / "shared"
    boot = f"import sys; sys.path[:0] = [{str(SRC)!r}, {str(shared)!r}]; from vera_hub.github_mcp import main; main()"
    windows = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
    windows["PYTHONIOENCODING"] = "cp1252"
    # одной строкой, как легко вписать в форму хаба: коннектор всё равно должен подняться
    client = StdioUpstream([sys.executable, "-c", boot, f"{DELETE_FLAG} vera-hub-probe"], windows)
    try:
        tools = (await asyncio.wait_for(client.request("tools/list", {}), timeout=10))["tools"]
        assert {t["name"] for t in tools} == {t.name for t in READ_TOOLS + WRITE_TOOLS}
        comment = next(t for t in tools if t["name"] == "issue_comment")
        assert "До согласования" in comment["inputSchema"]["properties"]["body"]["description"]
        result = await client.request("tools/call", {"name": "repos_list", "arguments": {}})
        assert result["isError"] and TOKEN_ENV in result["content"][0]["text"]
        broken = await client.request("tools/call", {"name": "repo_get",
                                                     "arguments": {"repo": "\ud800"}})
        assert "broken Unicode" in broken["content"][0]["text"]
    finally:
        await client.close()


def test_delete_flag_is_per_repo_and_validated(monkeypatch):
    seen: list[GithubConnector] = []

    async def fake_serve(conn: GithubConnector) -> None:
        seen.append(conn)

    monkeypatch.setattr("vera_hub.github_mcp.serve", fake_serve)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    main([])
    main([DELETE_FLAG, "vera-hub-probe", f"{DELETE_FLAG}=zapleoceo/Other", f"{DELETE_FLAG} third"])
    assert "deletable=0" in repr(seen[0]) and "deletable=3" in repr(seen[1])
    with pytest.raises(SystemExit):
        main([f"{DELETE_FLAG}=../muai"])
