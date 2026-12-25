"""Общий срок `/search`: медленная модель, исчерпанный срок, уход клиента. Данные синтетические."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import brain_search.agent as agent
import pytest
from bot_telegram import brain
from brain_search import app, budget, synthesis
from brain_search.agent_tools import ToolDescriptor
from brain_search.models import SearchQuery
from vera_shared import search_client

_TOOL = json.dumps({"action": "tool", "name": "look", "params": {}})
_DONE = json.dumps({"action": "answer", "text": "по собранному"})


def _model(monkeypatch, *replies: tuple[float, str]):
    """Модель, отвечающая по списку (задержка, ответ); возвращает полученные промпты."""
    prompts: list[str] = []
    queue = list(replies)

    async def chat(**kwargs):
        prompts.append(kwargs["messages"][-1]["content"])
        delay, reply = queue.pop(0)
        await asyncio.sleep(delay)
        return reply, {"provider": "x", "cost_usd": 0.0}

    tool = ToolDescriptor("look", "", {}, "builtin:look")
    monkeypatch.setattr(agent, "chat_async", chat)
    monkeypatch.setattr(agent, "collect_tools", AsyncMock(return_value=[tool]))
    monkeypatch.setattr(agent, "execute_tool", AsyncMock(return_value={"seen": "NOTE-1"}))
    monkeypatch.setattr(agent, "read_context", AsyncMock(return_value=agent.Observation()))
    monkeypatch.setattr(agent, "FINAL_ANSWER_RESERVE_S", 0.5)
    return prompts


async def _run(**kwargs):
    return await agent.run_agent(user_query="q", initial_context="", self_context="",
                                 history_block="", **kwargs)


@pytest.mark.asyncio
async def test_slow_step_is_cut_and_the_answer_comes_from_what_was_collected(monkeypatch):
    prompts = _model(monkeypatch, (0, _TOOL), (30, _TOOL), (0, _DONE))

    trace = await asyncio.wait_for(_run(timeout_s=0.8), 5)

    assert trace.answer == "по собранному"
    assert len(prompts) == 3
    assert "NOTE-1" in prompts[2] and "инструменты больше недоступны" in prompts[2]


@pytest.mark.asyncio
async def test_no_time_left_goes_straight_to_the_answer(monkeypatch):
    prompts = _model(monkeypatch, (0, _TOOL))

    trace = await _run(timeout_s=0.4)

    assert len(prompts) == 1 and "инструменты больше недоступны" in prompts[0]
    agent.execute_tool.assert_not_awaited()
    assert trace.answer == agent._LATE_STEP


@pytest.mark.asyncio
async def test_slow_tool_is_cut_by_the_deadline(monkeypatch):
    prompts = _model(monkeypatch, (0, _TOOL), (0, _DONE))

    async def slow(*_args):
        await asyncio.sleep(30)

    monkeypatch.setattr(agent, "execute_tool", slow)

    trace = await asyncio.wait_for(_run(timeout_s=0.7), 5)

    assert trace.answer == "по собранному" and len(prompts) == 2


@pytest.mark.asyncio
async def test_tool_cut_on_the_last_step_still_gets_the_final_answer(monkeypatch):
    prompts = _model(monkeypatch, (0, _TOOL), (0, _DONE))

    async def slow(*_args):
        await asyncio.sleep(30)

    monkeypatch.setattr(agent, "execute_tool", slow)

    trace = await asyncio.wait_for(_run(timeout_s=0.7, max_steps=1), 5)

    assert trace.answer == "по собранному" and len(prompts) == 2


@pytest.mark.asyncio
async def test_model_silent_to_the_end_still_returns_in_time(monkeypatch):
    _model(monkeypatch, (30, _DONE), (30, _DONE))

    trace = await asyncio.wait_for(_run(timeout_s=0.7), 5)

    assert trace.answer == agent._LATE_STEP


@pytest.mark.asyncio
async def test_direct_synthesis_gets_only_the_rest_of_the_deadline(monkeypatch):
    async def slow(**_kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(synthesis, "chat_async", slow)
    monkeypatch.setattr(synthesis, "self_context", AsyncMock(return_value=""))
    monkeypatch.setattr(synthesis, "read_context", AsyncMock(return_value=agent.Observation()))
    query = SearchQuery(q="q", use_agent=False)
    query._ends_at -= query.time_left() - 0.1

    response = await asyncio.wait_for(synthesis.answer(query.model_copy(), [], None), 5)

    assert "Не могу обратиться" in response.answer


@pytest.mark.asyncio
async def test_client_gone_cancels_the_work(monkeypatch):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def work(_query):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(app, "check_internal_secret", lambda _s: None)
    monkeypatch.setattr(app, "run_search", work)
    body = [{"type": "http.request", "body": b'{"q": "x"}', "more_body": False}]

    async def receive():
        if body:
            return body.pop()
        await started.wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/search", "query_string": b"",
             "headers": [(b"content-type", b"application/json")]}
    await asyncio.wait_for(app.app(scope, receive, AsyncMock()), 5)

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_clients_outwait_the_server(monkeypatch):
    waits: list[float] = []

    class Client:
        def __init__(self, *, timeout):
            waits.append(timeout)

        async def __aenter__(self):
            raise brain.BrainError("stop")

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(brain.httpx, "AsyncClient", Client)
    for call in (brain.ask_brain("q", 1, 1),
                 search_client.search_brain("http://search", "s", "q")):
        with pytest.raises(brain.BrainError):
            await call

    deadline = search_client.SEARCH_DEADLINE_S
    assert all(deadline < wait < 100 for wait in waits) and len(waits) == 2


def test_full_text_search_is_capped_without_the_live_budget():
    assert budget.DEFAULT.fts_timeout_ms
