"""MCP-хаб переживает странные ответы апстримов, выключенные коннекторы, большие тела и тихие проверки."""
from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from datetime import timedelta

import httpx
import pytest
from hub_support import FakeUpstream, router, row
from vera_hub import health
from vera_hub.app import MAX_REQUEST, MCP_PATH, build_app
from vera_hub.auth import AgentCtx
from vera_hub.catalog import Catalog
from vera_hub.errors import UpstreamError
from vera_hub.health import CONFIRM_EVERY, check_all, check_one
from vera_hub.rpc import HubRpc
from vera_hub.upstream_stdio import StdioUpstream
from vera_hub.upstreams import Registry
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CODES = [None, "", "E_LIMIT", [1], {"a": 1}]


class Rows:
    """Реестр, который тест меняет на ходу."""

    def __init__(self, *rows) -> None:
        self.rows = list(rows)

    async def __call__(self):
        return list(self.rows)


def _registry(rows: Rows, fakes=None) -> Registry:
    return Registry(loader=rows, http=router(fakes or {}))


@pytest.mark.parametrize("code", CODES)
async def test_an_odd_error_code_over_http_reaches_the_agent_as_an_error(code, monkeypatch):
    async def handler(request):
        msg = json.loads(request.content)
        if "id" not in msg:
            return httpx.Response(202)
        body = ({"result": {"protocolVersion": "2025-06-18"}} if msg["method"] == "initialize"
                else {"error": {"code": code, "message": "daily limit"}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], **body})

    monkeypatch.setattr("vera_hub.rpc.record_call", lambda *_, **__: None)
    reg = Registry(loader=Rows(row(1, "sniffer", "catalog", "https://c.example/")),
                   http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    reply = await HubRpc(reg, Catalog(reg)).handle(
        AgentCtx(1, "dot", ("sniffer",)),
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "sniffer__catalog__find"}})
    assert reply["error"] == {"code": -32000, "message": "sniffer/catalog: daily limit"}
    await reg.close()


_SERVER = textwrap.dedent("""
    import json, sys, time
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        name = (msg.get("params") or {}).get("name")
        body = {"result": {}}
        if name == "slow":
            time.sleep(1)
            body = {"result": {"done": True}}
        elif name == "odd":
            body = {"error": {"code": msg["params"]["arguments"]["code"], "message": None}}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **body}), flush=True)
""")


@pytest.fixture
def command(tmp_path) -> list[str]:
    script = tmp_path / "server.py"
    script.write_text(_SERVER, encoding="utf-8")
    return [sys.executable, str(script)]


async def test_an_odd_error_code_over_stdio_is_an_upstream_error(command):
    client = StdioUpstream(command, {})
    try:
        for code in CODES:
            with pytest.raises(UpstreamError, match="upstream error") as exc:
                await client.request("tools/call", {"name": "odd", "arguments": {"code": code}})
            assert (exc.value.kind, exc.value.code) == ("rpc", -32000)
    finally:
        await client.close()


def _stdio(command, **kw):
    return row(1, "aib", "tool", "", transport="stdio", command=command, timeout_s=20, **kw)


async def _started(command) -> tuple:
    rows = Rows(_stdio(command))
    reg = _registry(rows)
    (up,) = await reg.upstreams()
    await reg.call(up, "tools/list", {})
    return rows, reg, up, reg._clients[up.id][1]._proc


@pytest.mark.parametrize("left", ["disabled", "deleted"])
async def test_the_process_of_a_removed_connector_ends_on_the_next_refresh(command, left):
    rows, reg, _, proc = await _started(command)
    assert proc.returncode is None
    rows.rows = [_stdio(command, enabled=False)] if left == "disabled" else []
    await reg.upstreams(fresh=True)
    assert proc.returncode is not None and reg._clients == {}
    await reg.close()


@pytest.mark.parametrize("change", ["deleted", "edited"])
async def test_a_call_in_progress_finishes_before_its_client_closes(command, change):
    rows, reg, up, proc = await _started(command)
    call = asyncio.create_task(reg.call(up, "tools/call", {"name": "slow"}))
    await asyncio.sleep(0.2)
    rows.rows = [] if change == "deleted" else [_stdio(command, max_concurrency=5)]
    fresh = await reg.upstreams(fresh=True)
    for one in fresh:
        await reg.call(one, "tools/list", {})
    assert proc.returncode is None
    assert await call == {"done": True}
    assert proc.returncode is not None
    assert len(reg._clients) == len(fresh) and not reg._busy and not reg._retired
    await reg.close()


async def test_two_closing_connectors_do_not_break_a_finishing_call():
    """Обновление реестра закрывает два клиента, а рядом кончается вызов: каждый закрыт один раз."""
    closing = asyncio.Event()

    class Client:
        def __init__(self, broken: bool = False) -> None:
            self.closed, self.broken, self.answer = 0, broken, asyncio.Event()

        async def request(self, *_):
            await self.answer.wait()
            return {"done": True}

        async def close(self) -> None:
            self.closed += 1
            closing.set()
            await asyncio.sleep(0.05)
            if self.broken:
                raise OSError("already gone")

    rows = Rows(*(row(i, "aib", f"c{i}", "https://c.example/") for i in (1, 2, 3)))
    reg = _registry(rows)
    ups = await reg.upstreams()
    clients = [Client(broken=True), Client(), Client()]
    reg._clients = {up.id: (up, client) for up, client in zip(ups, clients, strict=True)}
    call = asyncio.create_task(reg.call(ups[2], "tools/call", {"name": "x"}))
    await asyncio.sleep(0)
    rows.rows = rows.rows[2:]
    refresh = asyncio.create_task(reg.upstreams(fresh=True))
    await closing.wait()
    clients[2].answer.set()
    assert await call == {"done": True}
    assert [up.id for up in await refresh] == [3]
    assert [client.closed for client in clients] == [1, 1, 0] and not reg._retired
    await reg.close()


async def test_an_oversized_body_is_refused_while_it_is_read():
    class Gate:
        async def resolve(self, _header):
            return AgentCtx(1, "dot", ("sniffer",))

    sent = 0

    async def endless():
        nonlocal sent
        for _ in range(64):
            sent += 1
            yield b" " * (MAX_REQUEST // 4)

    chunks = endless()

    async def receive():
        return {"type": "http.request", "body": await chunks.__anext__(), "more_body": True}

    answers = []

    async def send(message):
        answers.append(message)

    app = build_app(registry=_registry(Rows()), auth=Gate(), background=False)
    await app({"type": "http", "method": "POST", "path": MCP_PATH, "raw_path": MCP_PATH.encode(),
               "query_string": b"", "headers": [], "http_version": "1.1", "scheme": "http",
               "server": ("hub", 80), "client": ("a", 1), "root_path": ""}, receive, send)
    assert answers[0]["status"] == 413 and sent == 5


async def _passes(monkeypatch, **stored) -> list[tuple]:
    """Что один проход проверки записал рядом с тем, что в базе уже лежит."""
    rows = Rows(row(1, "sniffer", "catalog", "https://c.example/", **stored))
    reg = _registry(rows, {"c.example": FakeUpstream(["a", "b"])})
    seen: list[tuple] = []

    async def write(uid, state, error, tools, _latency):
        seen.append((uid, state, error, tools))

    await check_all(reg, Catalog(reg), write)
    monkeypatch.setattr(health, "set_health", write)
    before = len(seen)
    assert await check_one(reg, Catalog(reg), 1) and len(seen) == before + 1  # кнопка пишет всегда
    await reg.close()
    return seen[:before]


@pytest.mark.parametrize(("stored", "written"), [
    ({}, False),
    ({"health_at": timedelta(minutes=9)}, False),
    ({"health_at": CONFIRM_EVERY}, True),
    ({"health_at": None}, True),
    ({"health": "down", "health_error": "timeout: slow"}, True),
    ({"health": "unknown"}, True),
    ({"tool_count": 1}, True),
])
async def test_health_is_stored_on_a_change_and_as_a_rare_confirmation(monkeypatch, stored, written):
    ago = stored.get("health_at", timedelta(minutes=1))
    base = {"health": "ok", "health_error": "", "tool_count": 2, **stored,
            "health_at": None if ago is None else utc_naive_now() - ago}
    assert await _passes(monkeypatch, **base) == ([(1, "ok", "", 2)] if written else [])
