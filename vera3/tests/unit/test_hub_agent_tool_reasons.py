"""agent_tools: each failure has a short reason code, the log has no arguments or texts."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import httpx
import pytest
from vera_shared.hub import agent_tools

pytestmark = pytest.mark.asyncio
SUBJECT = "persona:1"
NAME = "office__issues__read"
KEY = "k" * 40
SECRET_ARG = "argument-value-not-for-logs"
ANSWER_TEXT = "answer-text-not-for-logs"


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", KEY)
    state = SimpleNamespace(reply=None, requests=[])

    async def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        reply = state.reply
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return await reply(request)
        return reply

    def client(**kw) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(agent_tools, "httpx", SimpleNamespace(AsyncClient=client))
    return state


def _request() -> httpx.Request:
    return httpx.Request("POST", "http://mcp-hub:8000" + agent_tools.PATH)


@pytest.mark.parametrize("reply,reason", [
    (httpx.ReadTimeout("slow", request=_request()), agent_tools.TIMEOUT),
    (httpx.ConnectError("refused", request=_request()), agent_tools.UNREACHABLE),
    (httpx.ConnectTimeout("no route", request=_request()), agent_tools.UNREACHABLE),
    (httpx.RemoteProtocolError("cut", request=_request()), agent_tools.UNREACHABLE),
    (httpx.Response(403, text=ANSWER_TEXT), agent_tools.REFUSED),
    (httpx.Response(400), agent_tools.REFUSED),
    (httpx.Response(413), agent_tools.TOO_LARGE),
    (httpx.Response(500, text=ANSWER_TEXT), agent_tools.HUB_FAILED),
    (httpx.Response(503), agent_tools.HUB_FAILED),
    (httpx.Response(302, headers={"Location": "http://other"}), agent_tools.BAD_ANSWER),
    (httpx.Response(200, text="not json " + ANSWER_TEXT), agent_tools.BAD_ANSWER),
    (httpx.Response(200, json=[ANSWER_TEXT]), agent_tools.BAD_ANSWER),
    (httpx.Response(200, json={"isError": True, "content": []}), agent_tools.REFUSED),
    (httpx.Response(200, json={"text": ANSWER_TEXT}), agent_tools.BAD_ANSWER),
])
async def test_each_failure_names_its_reason(hub, caplog, reply, reason):
    hub.reply = reply
    with caplog.at_level(logging.WARNING, logger=agent_tools.__name__):
        result = await agent_tools.call_tool(SUBJECT, NAME, {"id": SECRET_ARG})
    assert result == {"content": [{"type": "text", "text": f"Hub tool call failed: {reason}"}],
                      "isError": True, "reason": reason}
    assert reason in agent_tools.REASONS
    logged = caplog.text
    assert f"reason={reason}" in logged and f"tool={NAME}" in logged and "op=call" in logged
    signature = hub.requests[0].headers[agent_tools.SIGNATURE]
    for private in (SECRET_ARG, ANSWER_TEXT, KEY, signature, "slow", "no route"):
        assert private not in logged


async def test_no_key_and_too_large_send_nothing(hub, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=agent_tools.__name__):
        big = await agent_tools.call_tool(SUBJECT, NAME, {"x": "y" * agent_tools.MAX_BYTES})
        nan = await agent_tools.call_tool(SUBJECT, NAME, {"x": float("nan")})
        monkeypatch.delenv("HUB_SECRET_KEY")
        missing = await agent_tools.call_tool(SUBJECT, NAME, {})
        monkeypatch.setenv("HUB_SECRET_KEY", "short")
        short = await agent_tools.call_tool(SUBJECT, NAME, {})
    assert [r["reason"] for r in (big, nan, missing, short)] == [
        agent_tools.TOO_LARGE, agent_tools.TOO_LARGE, agent_tools.NO_KEY, agent_tools.NO_KEY]
    assert hub.requests == [] and "y" * 100 not in caplog.text


async def test_short_search_key_is_no_key(hub, monkeypatch):
    monkeypatch.setenv("HUB_SEARCH_KEY", "short")
    result = await agent_tools.call_tool("tool:vera:search", NAME, {})
    assert result["reason"] == agent_tools.NO_KEY and hub.requests == []


async def test_success_is_passed_unchanged(hub):
    body = {"content": [{"type": "text", "text": "ok"}], "isError": False}
    hub.reply = httpx.Response(200, json=body)
    assert await agent_tools.call_tool(SUBJECT, NAME, {}) == body
    hub.reply = httpx.Response(200, json={"tools": [{"name": NAME}]})
    assert await agent_tools.list_tools(SUBJECT) == [{"name": NAME}]


async def test_listing_failure_is_empty_or_strict(hub, caplog):
    hub.reply = httpx.Response(503)
    with caplog.at_level(logging.WARNING, logger=agent_tools.__name__):
        assert await agent_tools.list_tools(SUBJECT) == []
    assert "op=list" in caplog.text and "reason=hub_failed" in caplog.text
    with pytest.raises(agent_tools.HubToolError) as failed:
        await agent_tools.list_tools(SUBJECT, strict=True)
    assert failed.value.reason == agent_tools.HUB_FAILED
    hub.reply = httpx.Response(200, json={"tools": "not a list"})
    with pytest.raises(agent_tools.HubToolError) as shaped:
        await agent_tools.list_tools(SUBJECT, strict=True)
    assert shaped.value.reason == agent_tools.BAD_ANSWER


async def test_a_forged_tool_name_does_not_reach_the_log(hub, caplog):
    hub.reply = httpx.Response(403)
    with caplog.at_level(logging.WARNING, logger=agent_tools.__name__):
        await agent_tools.call_tool(SUBJECT, "x\nreason=ok " + SECRET_ARG, {})
    assert SECRET_ARG not in caplog.text and "tool=-" in caplog.text


async def test_cancel_is_not_swallowed(hub):
    started = asyncio.Event()

    async def stuck(_request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    hub.reply = stuck
    for job in (agent_tools.call_tool(SUBJECT, NAME, {}), agent_tools.list_tools(SUBJECT)):
        task = asyncio.create_task(job)
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        started.clear()
