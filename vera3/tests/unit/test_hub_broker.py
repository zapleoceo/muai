"""Коннектор `aib/broker` поверх AIbroker `/management/*`: чтение, запись, запуск.

Проверки: права и флаг записи, имя агента для журнала, отказ без ключа, ни одного секрета в
ответах и логах, честный исход при обрыве связи и ни одного повтора.
"""
from __future__ import annotations

import io
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from hub_support import HUB_KEY, row
from sqlalchemy.exc import OperationalError
from vera_hub import agent_tools, caller, upstreams
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.broker_clean import MAX_PART, clean, reason
from vera_hub.broker_mcp import KEY_ENV, BrokerConnector, main, serve
from vera_hub.broker_ops import OPS
from vera_hub.calls import drain_calls
from vera_hub.meta import MetaTools
from vera_hub.upstream_stdio import StdioUpstream
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.names import HubNameError, allowed, normalize_allow

KEY = "ab" * 32
LEAK = "".join(('sk-provi', 'der-LEAK', '-0123456', '789'))
PROJECT_KEY = "aib_prj_SYNTHETIC0123456789"
SRC = Path(__file__).resolve().parents[2] / "services" / "mcp-hub" / "src"
RUN = {"operation": "jobs.run", "params": {"project_id": 3, "queue": "agent.office"},
       "body": {"messages": [{"role": "user", "content": "hi"}]}, "idempotency_key": "run-1"}


class FakeBroker:
    def __init__(self, status: int = 200, body: Any = None,
                 error: Exception | None = None) -> None:
        self.status, self.body, self.error = status, body if body is not None else {"ok": 1}, error
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if isinstance(self.body, bytes):
            return httpx.Response(self.status, content=self.body)
        return httpx.Response(self.status, json=self.body)


def connector(fake: FakeBroker, writes: bool = True) -> BrokerConnector:
    return BrokerConnector(KEY, writes=writes, transport=httpx.MockTransport(fake))


async def call(conn: BrokerConnector, name: str, args: dict[str, Any] | None = None,
               agent: str = "") -> dict[str, Any]:
    params: dict[str, Any] = {"name": name, "arguments": args or {}}
    if agent:
        params = caller.with_caller(params, {caller.AGENT_HEADER: agent})
    reply = await conn.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    assert reply is not None
    return reply["result"]


def said(result: dict[str, Any]) -> dict[str, Any]:
    return json.loads(result["content"][0]["text"])


def example(op_name: str) -> dict[str, Any]:
    op = OPS[op_name]
    args: dict[str, Any] = {"operation": op.name,
                            "params": {name: 7 for name in op.path_params()}}
    if op.body:
        args["body"] = {"x": 1}
    if op.kind == "run":
        args["idempotency_key"] = "k"
    return args


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(OPS))
async def test_every_operation_goes_to_its_own_route_with_the_key(name):
    fake, op = FakeBroker(), OPS[name]
    result = await call(connector(fake), op.kind, example(name), agent="claude-duet")
    assert not result["isError"], result
    (sent,) = fake.requests
    assert (sent.method, sent.url.host, sent.url.scheme) == (op.method, "aib.zapleo.com", "https")
    path = op.path
    for param in op.path_params():
        path = path.replace("{" + param + "}", "7")
    assert sent.url.path == "/management" + path
    assert sent.headers["x-console-key"] == KEY
    assert sent.headers["x-vera-hub-agent"] == "claude-duet"
    assert ("idempotency-key" in sent.headers) is (op.kind == "run")


def test_the_list_keeps_reads_apart_from_changes():
    for op in OPS.values():
        if op.kind == "read":  # единственный POST на чтение — проверка версии цепочки
            assert op.method == "GET" or op.name == "queues.check"
        else:
            assert op.method != "GET"
    assert not any("rotate-token" in op.path for op in OPS.values())


@pytest.mark.asyncio
async def test_annotations_and_the_writes_flag():
    async def tools(conn: BrokerConnector) -> dict[str, Any]:
        listed = await conn.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {t["name"]: t for t in listed["result"]["tools"]}

    fake = FakeBroker()
    reader, full = connector(fake, writes=False), connector(fake)
    assert set(await tools(reader)) == {"catalog", "read"}
    marks = {n: t["annotations"] for n, t in (await tools(full)).items()}
    assert {n for n, m in marks.items() if m["readOnlyHint"]} == {"catalog", "read"}
    assert {n for n, m in marks.items() if m.get("destructiveHint")} == {"write", "run"}
    refused = await call(reader, "write", example("projects.delete"))
    assert refused["isError"] and "off" in said(refused)["error"]
    assert {o["tool"] for o in said(await call(reader, "catalog"))["operations"]} == {"read"}
    # запись не пройдёт под видом чтения
    smuggled = await call(full, "read", example("projects.delete"))
    assert smuggled["isError"] and "write" in said(smuggled)["error"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_catalog_describes_what_to_send():
    conn = connector(FakeBroker())
    brief = said(await call(conn, "catalog"))
    assert {o["operation"] for o in brief["operations"]} == set(OPS)
    (limits,) = said(await call(conn, "catalog", {"search": "projects.limits"}))["operations"]
    assert limits["params_required"] == ["project_id"] and "version" in limits["body"]
    assert (await call(conn, "catalog", {"search": 5}))["isError"]
    for name in ("save", "draft", "activate", "rollback"):
        assert "agent.sniffer меняет только Дмитрий, по его прямому слову" in OPS[f"queues.{name}"].about


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("read", {}), ("read", {"operation": "nope"}), ("read", {"operation": ["usage"]}),
    ("read", {"operation": "queues.get"}),
    ("read", {"operation": "queues.get", "params": {"name": "../usage"}}),
    ("read", {"operation": "queues.get", "params": {"name": "a/b"}}),
    ("read", {"operation": "queues.get", "params": {"name": {"a": 1}}}),
    ("read", {"operation": "usage", "params": {"project": 1}}),
    ("read", {"operation": "usage", "params": [1]}),
    ("read", {"operation": "usage", "body": {}}), ("read", {"operation": "usage", "offset": -1}),
    ("write", {"operation": "projects.edit", "params": {"project_id": 1}}),
    ("write", {"operation": "projects.edit", "params": {"project_id": 1}, "body": "x"}),
    ("write", {"operation": "projects.delete", "params": {"project_id": 1}, "body": {"a": 1}}),
    ("run", {k: v for k, v in RUN.items() if k != "idempotency_key"}),
    ("run", {**RUN, "idempotency_key": "два слова"}), ("nope", {})])
async def test_bad_arguments_never_reach_broker(name, args):
    fake = FakeBroker()
    assert (await call(connector(fake), name, args))["isError"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_query_body_and_run_key_are_passed_as_given():
    fake = FakeBroker()
    conn = connector(fake)
    await call(conn, "read", {"operation": "holds.list", "params": {"aged": True, "page": 2}})
    assert dict(fake.requests[-1].url.params) == {"aged": "true", "page": "2"}
    await call(conn, "run", RUN)
    sent = fake.requests[-1]
    assert sent.url.path == "/management/projects/3/jobs"
    assert dict(sent.url.params) == {"queue": "agent.office"}
    assert json.loads(sent.content) == RUN["body"] and sent.headers["idempotency-key"] == "run-1"


@pytest.mark.asyncio
async def test_no_secret_in_answers_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    dirty = {"project_key": PROJECT_KEY, "project_key_prefix": "aib_prj_SYN", "token": LEAK,
             "items": [{"api_key": LEAK, "label": "main", "note": f"was {LEAK} and {PROJECT_KEY}"}],
             "echo": f"header {KEY}", f"field {LEAK}": 1, "tokens_in": 5}
    results = [await call(connector(FakeBroker(200, dirty)), "read", {"operation": "usage"})]
    assert said(results[0])["data"]["items"][0]["label"] == "main"
    assert said(results[0])["data"]["tokens_in"] == 5
    invalid = {"detail": [{"loc": ["body", "token"], "msg": "too short", "input": LEAK}]}
    for status, body in ((401, dirty), (403, {"detail": f"no {PROJECT_KEY}"}), (409, {"detail": dirty}),
                         (422, invalid), (429, {"error": "cap", "message": f"key {KEY}"}),
                         (500, dirty), (502, f"<html>{LEAK}</html>".encode())):
        results.append(await call(connector(FakeBroker(status, body)), "write",
                                  example("provider_keys.create")))
        assert results[-1]["isError"] and said(results[-1])["status"] == status
    everything = json.dumps(results) + caplog.text + repr(connector(FakeBroker()))
    for secret in (KEY, LEAK, PROJECT_KEY, "aib_prj_SYN"):
        assert secret not in everything
    assert said(results[4])["reason"] == [{"field": "token", "problem": "too short"}]
    for key in ("AQ.Ab8" + "x" * 40, "ghp_" + "a1" * 18, "gho_" + "a1" * 18, "github_pat_" + "a_1" * 20,
                "r8_" + "b2" * 18):
        assert clean({"note": f"key={key}, end"}) == {"note": "key=[hidden], end"}
    assert clean("FAQ.Answers_to_the_question") == "FAQ.Answers_to_the_question"
    assert clean({"note": "sk-1"}) == {"note": "sk-1"} and reason("text") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadTimeout("t"), httpx.RemoteProtocolError("cut"),
                                   httpx.ReadError("reset"), httpx.WriteError("reset")])
async def test_a_broken_connection_is_an_unknown_outcome_and_never_repeated(error):
    fake = FakeBroker(error=error)
    conn = connector(fake)
    run, write = await call(conn, "run", RUN), await call(conn, "write", example("projects.delete"))
    assert len(fake.requests) == 2  # по одному запросу на вызов
    assert said(run)["outcome"] == "unknown" and "same idempotency_key" in said(run)["next"]
    assert said(write)["outcome"] == "unknown" and "Read the current state" in said(write)["next"]
    assert "outcome" not in said(await call(conn, "read", {"operation": "usage"}))


@pytest.mark.asyncio
async def test_gateway_errors_are_unknown_and_refusals_are_not():
    for status, unclear in ((502, True), (504, True), (503, True), (403, False), (429, False)):
        fake = FakeBroker(status, {"detail": "x"})
        assert ("outcome" in said(await call(connector(fake), "run", RUN))) is unclear
        assert len(fake.requests) == 1
    unsent = FakeBroker(error=httpx.ConnectError("refused"))
    assert "nothing was sent" in said(await call(connector(unsent), "run", RUN))["error"]
    odd = said(await call(connector(FakeBroker(202, b"<html>")), "run", RUN))
    assert odd["outcome"] == "unknown" and "shape" in odd["error"]


@pytest.mark.asyncio
async def test_deadline_ends_a_silent_broker(monkeypatch):
    monkeypatch.setattr("vera_hub.broker_mcp.DEADLINE_S", 0.05)

    async def silent(_request: httpx.Request) -> httpx.Response:
        import asyncio
        await asyncio.sleep(5)
        raise AssertionError

    conn = BrokerConnector(KEY, writes=True, transport=httpx.MockTransport(silent))
    assert said(await call(conn, "run", RUN))["outcome"] == "unknown"


@pytest.mark.asyncio
async def test_without_a_key_nothing_is_sent():
    fake = FakeBroker()
    conn = BrokerConnector("short", writes=True, transport=httpx.MockTransport(fake))
    for name, args in (("read", {"operation": "usage"}), ("run", RUN)):
        assert KEY_ENV in said(await call(conn, name, args))["error"]
    assert fake.requests == []


@pytest.mark.asyncio
async def test_long_and_empty_answers():
    items = [{"id": i, "note": "ж" * 100} for i in range(1500)]
    conn = connector(FakeBroker(200, items))
    text, offset = "", 0
    while offset is not None:
        got = said(await call(conn, "read", {"operation": "requests.list", "offset": offset}))
        assert len(got["json_part"]) <= MAX_PART
        text, offset = text + got["json_part"], got.get("next_offset")
    assert json.loads(text) == items
    gone = connector(FakeBroker(204, b""))
    assert said(await call(gone, "write", example("projects.delete"))) == {"data": {"done": True}}
    nothing = connector(FakeBroker(200, b"null"))
    status = await call(nothing, "read", example("subscriptions.login_status"))
    assert said(status) == {"data": None}


class _InProcess:
    """Клиент апстрима хаба, который вместо stdio-процесса зовёт коннектор напрямую."""

    def __init__(self, conn: BrokerConnector) -> None:
        self.conn = conn

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        reply = await self.conn.handle({"jsonrpc": "2.0", "id": 1, "method": method,
                                        "params": caller.with_caller(params, extra or {})})
        return reply["result"]

    async def close(self) -> None:
        return None


class _Hub:
    """Хаб с коннектором Брокера: агенты с правами, журнал вызовов и поддельный Брокер."""

    def __init__(self, monkeypatch, allow: dict[str, list[str]]) -> None:
        monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
        self.broker, self.log = FakeBroker(), []
        monkeypatch.setattr(upstreams, "_build", lambda up, http: _InProcess(connector(self.broker)))

        async def journal(fields: dict[str, Any]) -> None:
            self.log.append((fields["agent"], fields["tool"], fields["status"]))
        monkeypatch.setattr("vera_hub.calls.insert_call", journal)
        self.agents = {name: HubAgentRow(id=i, name=name, allow=grants, tools_mode="full")
                       for i, (name, grants) in enumerate(allow.items(), 1)}
        rows = [row(1, "aib", "broker", "", transport="stdio",
                    command=["python", "-m", "vera_hub.broker_mcp", "--allow-writes"])]
        self.rights_down = False

        async def loader():
            return rows

        async def lookup(token: str):
            return self.agents.get(token.removeprefix("vhub_"))

        async def rights(agent_id: int):
            if self.rights_down:
                raise OperationalError("select", {}, Exception("down"))
            return next((a for a in self.agents.values() if a.id == agent_id), None)

        async def touch(_id: int) -> None:
            return None

        self.app = build_app(Registry(loader=loader), AgentAuth(lookup, touch), background=False,
                             meta=lambda reg, cat: MetaTools(reg, cat, rights=rights))

    async def post(self, agent: str, method: str, params: dict[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://hub") as c:
            reply = await c.post(MCP_PATH, headers={"Authorization": f"Bearer vhub_{agent}"},
                                 json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        await drain_calls()
        return reply

    async def tools(self, agent: str) -> set[str]:
        listed = (await self.post(agent, "tools/list", {})).json()["result"]["tools"]
        return {t["name"].removeprefix("aib__broker__") for t in listed}

    async def call(self, agent: str, tool: str, args: dict[str, Any], **extra: Any) -> dict[str, Any]:
        params = {"name": f"aib__broker__{tool}", "arguments": args, **extra}
        return (await self.post(agent, "tools/call", params)).json()


def refused(reply: dict[str, Any]) -> bool:
    return "error" in reply and reply["error"]["message"].startswith("unknown tool")


READERS = {"star": ["*"], "project": ["aib"], "old": ["aib/broker"],
           "mixed": ["*", "aib", "aib/broker", "sniffer/owner"]}
WRITER = {"claude-duet": ["*", "aib/broker:write"], "dot": ["*", "sniffer/owner", "aib/broker:write"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", sorted(READERS))
async def test_star_and_old_grants_only_read(monkeypatch, agent):
    hub = _Hub(monkeypatch, READERS)
    assert await hub.tools(agent) == {"catalog", "read"}
    assert not (await hub.call(agent, "read", {"operation": "usage"}))["result"]["isError"]
    assert len(hub.broker.requests) == 1
    for tool, args in (("write", example("projects.delete")), ("run", RUN), ("new_tool", {})):
        assert refused(await hub.call(agent, tool, args))
    assert len(hub.broker.requests) == 1  # отказал хаб, до Брокера запись не дошла
    assert (agent, "aib__broker__write:projects.delete", "denied") in hub.log


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", sorted(WRITER))
async def test_a_named_agent_writes_and_runs_under_its_own_name(monkeypatch, agent):
    hub = _Hub(monkeypatch, WRITER)
    assert await hub.tools(agent) == {"catalog", "read", "write", "run"}
    forged = {"_meta": {caller.CALLER_META: {caller.AGENT_HEADER: "somebody"}}}
    assert not (await hub.call(agent, "write", example("projects.delete"), **forged))["result"]["isError"]
    assert not (await hub.call(agent, "run", RUN))["result"]["isError"]
    # имя из токена, а не из запроса агента
    assert [r.headers["x-vera-hub-agent"] for r in hub.broker.requests] == [agent, agent]
    assert [e for e in hub.log if e[1].startswith("aib")] == [
        (agent, "aib__broker__write:projects.delete", "ok"), (agent, "aib__broker__run:jobs.run", "ok")]


@pytest.mark.asyncio
async def test_a_revoked_write_right_stops_the_next_call(monkeypatch):
    hub = _Hub(monkeypatch, {"probe": ["aib/broker:write"]})
    assert not (await hub.call("probe", "run", RUN))["result"]["isError"]
    hub.agents["probe"].allow = ["aib/broker"]  # вход по токену ещё 30 с помнит прежние права
    assert refused(await hub.call("probe", "run", RUN))
    assert not (await hub.call("probe", "read", {"operation": "usage"}))["result"]["isError"]
    hub.agents["probe"].allow = ["aib/broker:write"]
    hub.rights_down = True
    assert "rights are unavailable" in (await hub.call("probe", "run", RUN))["error"]["message"]
    hub.rights_down = False
    del hub.agents["probe"]  # агент выключен
    assert refused(await hub.call("probe", "write", example("projects.delete")))
    assert len(hub.broker.requests) == 2


@pytest.mark.asyncio
async def test_other_agents_and_strangers_get_nothing(monkeypatch):
    hub = _Hub(monkeypatch, {"probe": ["sniffer/catalog"]})
    assert await hub.tools("probe") == set()
    assert refused(await hub.call("probe", "read", {"operation": "usage"}))
    assert (await hub.post("stranger", "tools/list", {})).status_code == 401
    assert hub.broker.requests == []


@pytest.mark.asyncio
async def test_the_catalog_mode_keeps_the_same_rights(monkeypatch):
    monkeypatch.setenv("HUB_CATALOG_MODE", "on")
    hub = _Hub(monkeypatch, {"star": ["*"], "dot": ["*", "aib/broker:write"]})
    for name, tools in (("star", {"catalog", "read"}), ("dot", {"catalog", "read", "write", "run"})):
        hub.agents[name].tools_mode = "catalog"
        listed = await hub.post(name, "tools/call", {"name": "hub_tools",
                                                     "arguments": {"connector": "aib/broker"}})
        found = listed.json()["result"]["structuredContent"]["tools"]
        assert {t["name"].removeprefix("aib__broker__") for t in found} == tools
        done = await hub.post(name, "tools/call", {"name": "hub_call", "arguments": {
            "name": "aib__broker__run", "arguments": RUN}})
        assert refused(done.json()) is (name == "star")
    assert len(hub.broker.requests) == 1


@pytest.mark.parametrize(("project", "slug", "read", "unknown"), [
    ("aib", "broker", "read", "read_and_change"),
    ("personal", "veranda", "order_staff_status", "future_status"),
])
def test_agents_of_the_pult_get_no_writes_whatever_the_description_says(project, slug, read, unknown):
    up = upstreams.Upstream.of(row(1, project, slug, "", transport="stdio", command=["x"]))
    harmless = {"description": "", "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True}}
    assert agent_tools._spec(up, {**harmless, "name": read}, "") is not None
    assert agent_tools._spec(up, {**harmless, "name": unknown}, "") is None


def test_the_write_grant_is_kept_apart():
    assert normalize_allow(["*", "aib", "AIB/broker:write"]) == ["*", "aib/broker:write"]
    assert allowed(["aib/broker:write"], "aib", "broker") and not allowed(["aib/broker:write"], "aib", "other")
    for bad in ("*:write", "aib:write", "vera/room:write", "aib/broker:admin", "aib/broker:write:x"):
        with pytest.raises(HubNameError):
            normalize_allow([bad])


def test_the_caller_name_is_checked():
    for meta in (None, 5, {}, {caller.CALLER_META: 1},
                 {caller.CALLER_META: {caller.AGENT_HEADER: "a\r\nX-Admin-Key: 1"}}):
        assert caller.caller_of({"_meta": meta}) == ""


def _boot(module_main: str) -> tuple[list[str], dict[str, str]]:
    code = f"import sys; sys.path.insert(0, {str(SRC)!r}); {module_main}"
    # Windows без SYSTEMROOT не поднимает asyncio в дочернем процессе; на Linux (CI) пусто
    return [sys.executable, "-c", code], {k: os.environ[k] for k in ("SYSTEMROOT",)
                                          if k in os.environ}


@pytest.mark.asyncio
async def test_stdio_process_speaks_mcp_without_key():
    """Тот же модуль, что хаб запускает на проде, отдельным процессом; ключа нет — честный отказ."""
    client = StdioUpstream(*_boot("from vera_hub.broker_mcp import main; main()"))
    try:
        tools = (await client.request("tools/list", {}))["tools"]
        assert {t["name"] for t in tools} == {"catalog", "read"}
        result = await client.request("tools/call", {
            "name": "read", "arguments": {"operation": "usage"}}, {caller.AGENT_HEADER: "dot"})
        assert result["isError"] and KEY_ENV in result["content"][0]["text"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stdio_client_tells_the_process_who_calls():
    echo = ("import json\nfor line in sys.stdin:\n m = json.loads(line)\n"
            " if 'id' in m: print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], "
            "'result': m['params']}), flush=True)")
    client = StdioUpstream(*_boot("exec(" + repr(echo) + ")"))
    try:
        got = await client.request("tools/call", {"name": "x"}, {caller.AGENT_HEADER: "dot"})
        assert caller.caller_of(got) == "dot" and got["name"] == "x"
        assert "_meta" not in await client.request("tools/list", {}, {caller.AGENT_HEADER: "dot"})
    finally:
        await client.close()


def test_writes_flag_is_opt_in(monkeypatch):
    seen: list[BrokerConnector] = []

    async def fake_serve(conn: BrokerConnector) -> None:
        seen.append(conn)

    monkeypatch.setattr("vera_hub.broker_mcp.serve", fake_serve)
    monkeypatch.setenv(KEY_ENV, KEY)
    main([])
    main(["--allow-writes"])
    assert "write" not in seen[0].tools and {"write", "run"} <= set(seen[1].tools)


@pytest.mark.asyncio
async def test_serve_answers_line_by_line(monkeypatch, capsys):
    call_line = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "read", "arguments": {"operation": "usage"}}}
    lines = "\n".join([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}), "not json",
                       json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                       json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize"}),
                       json.dumps(call_line),
                       json.dumps({**call_line, "id": 4, "params": {"name": "read",
                                                                    "arguments": [1]}}),
                       json.dumps({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})]) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(lines))
    await serve(connector(FakeBroker(200, b'{"text": "\\ud800"}')))  # битый Unicode не роняет поток
    replies = {r["id"]: r for r in map(json.loads, capsys.readouterr().out.splitlines())}
    assert set(replies) == {1, 2, 3, 4, 5}
    assert replies[2]["result"]["serverInfo"]["name"] == "vera-broker"
    assert not replies[3]["result"]["isError"]
    assert replies[4]["error"]["code"] == -32602 and replies[5]["error"]["code"] == -32601
