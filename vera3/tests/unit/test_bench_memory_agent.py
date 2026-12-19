"""scripts/bench_memory: цикл агента, оценщик и MCP-клиент на подставных LLM и HTTP."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

sys.path.append(str(Path(__file__).resolve().parents[2] / "scripts"))

from bench_memory import mcp_http  # noqa: E402
from bench_memory.agent import FINAL_NUDGE, AnswerAgent  # noqa: E402
from bench_memory.judge import judge  # noqa: E402

pytestmark = pytest.mark.asyncio


def _usage(i: int = 100, o: int = 10) -> SimpleNamespace:
    return SimpleNamespace(input_tokens=i, output_tokens=o)


def _tool_use(name: str, args: dict, uid: str = "t1") -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, input=args, id=uid)


def _resp(stop: str, *blocks: Any) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop, content=list(blocks), usage=_usage())


def _text(t: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=t)


class FakeClient:
    def __init__(self, script: list[SimpleNamespace] | None = None, always: Any = None) -> None:
        self._script = list(script or [])
        self._always = always
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    async def create(self, **kw: Any) -> SimpleNamespace:
        self.calls.append({**kw, "messages": list(kw["messages"])})
        if self._always and kw.get("tool_choice") != {"type": "none"}:
            return self._always
        return self._script.pop(0)


class FakeMcp:
    def __init__(self, replies: dict[str, tuple[str, bool]]) -> None:
        self.replies = replies
        self.seen: list[tuple[str, dict]] = []

    async def call(self, name: str, arguments: dict) -> tuple[str, bool]:
        self.seen.append((name, arguments))
        reply = self.replies[name]
        if isinstance(reply, Exception):
            raise reply
        return reply


def _agent(client: FakeClient, mcp: FakeMcp, rounds: int = 5, chars: int = 1000) -> AnswerAgent:
    return AnswerAgent(client, [{"name": "search"}], mcp, model="m",
                       max_tool_rounds=rounds, max_tool_chars=chars)


async def test_agent_runs_tool_then_answers() -> None:
    client = FakeClient([_resp("tool_use", _text("ищу"), _tool_use("search", {"query": "x"})),
                         _resp("end_turn", _text("Ответ: да (событие 42)."))])
    mcp = FakeMcp({"search": ('{"results": [{"event_id": 42}]}', False)})
    run = await _agent(client, mcp).answer("вопрос?")
    assert run.answer == "Ответ: да (событие 42)."
    assert run.seen_ids == {42}
    assert [c["tool"] for c in run.tool_calls] == ["search"]
    assert run.usage.calls == 2 and run.usage.input_tokens == 200
    assert run.usage.cost_usd == pytest.approx(2 * (100 * 0.10 + 10 * 0.50) / 1e6)
    assert not run.hit_limit
    last = client.calls[1]["messages"][-1]["content"]
    assert last == [{"type": "tool_result", "tool_use_id": "t1",
                     "content": '{"results": [{"event_id": 42}]}'}]
    assert "tool_choice" not in client.calls[1]


async def test_agent_tool_error_and_truncation_reach_model() -> None:
    client = FakeClient([_resp("tool_use", _tool_use("search", {}, "a"),
                               _tool_use("get_event", {"event_id": 1}, "b")),
                         _resp("end_turn", _text("не нашёл"))])
    mcp = FakeMcp({"search": ("x" * 50, False), "get_event": RuntimeError("boom")})
    run = await _agent(client, mcp, chars=10).answer("q")
    results = client.calls[1]["messages"][-1]["content"]
    assert results[0]["content"].startswith("x" * 10) and "обрезано" in results[0]["content"]
    assert results[1]["is_error"] is True and results[1]["content"].startswith("RuntimeErr")
    assert [c["error"] for c in run.tool_calls] == [False, True]


async def test_agent_stops_at_tool_limit_with_final_answer() -> None:
    client = FakeClient([_resp("end_turn", _text("по найденному: нет"))],
                        always=_resp("tool_use", _tool_use("search", {"query": "x"})))
    mcp = FakeMcp({"search": ("{}", False)})
    run = await _agent(client, mcp, rounds=2).answer("q")
    assert run.hit_limit
    assert len(run.tool_calls) == 2
    assert client.calls[-1]["tool_choice"] == {"type": "none"}
    assert client.calls[-1]["messages"][-1]["content"][-1] == {"type": "text", "text": FINAL_NUDGE}
    assert run.answer == "по найденному: нет"


async def test_judge_uses_json_schema_and_returns_verdict() -> None:
    client = FakeClient([_resp("end_turn", _text('{"label": "CLOSED", "reason": "сходится"}'))])
    v = await judge(client, "j", "вопрос", "ответ 7", 7, "эталон")
    assert (v.label, v.reason, v.input_tokens) == ("CLOSED", "сходится", 100)
    call = client.calls[0]
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "Эталонное событие 7" in call["messages"][0]["content"]


async def test_mcp_session_retries_429_then_calls_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def _sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(mcp_http.asyncio, "sleep", _sleep)
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer tok"
        if body.get("method") == "initialize":
            return httpx.Response(200, json={"result": {}}, headers={"Mcp-Session-Id": "s1"})
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        assert request.headers["Mcp-Session-Id"] == "s1"
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429)
        sse = "data: " + json.dumps({"result": {"content": [{"text": "ok"}], "isError": True}})
        return httpx.Response(200, text=sse)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        session = mcp_http.McpSession("https://mcp.test/mcp", "tok", http)
        assert await session.call("search", {"query": "x"}) == ("ok", True)
    assert len(sleeps) == 1
