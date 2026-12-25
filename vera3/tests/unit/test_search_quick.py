"""brain-search quick=true: один быстрый вызов LLM без поиска; отказ — QUICK_DECLINE."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from brain_search import app as search_app
from brain_search import quick
from brain_search.models import AnswerResponse, SearchQuery
from vera_shared.llm.client import LLMCallFailed
from vera_shared.voice_help.quick_route import QUICK_DECLINE

pytestmark = pytest.mark.asyncio


async def test_answer_uses_fast_capability_without_retrieval():
    llm = AsyncMock(return_value=(" 17² = 289. ", {"provider": "p", "cost_usd": 0.001}))
    with patch.object(quick, "chat_async", llm):
        out = await quick.quick_answer("17 в квадрате сколько")
    assert (out.answer, out.provider, out.results) == ("17² = 289.", "p", [])
    kwargs = llm.await_args.kwargs
    assert kwargs["capability"] == "chat:fast" and kwargs["workflow"] == "search"
    system, user = kwargs["messages"]
    assert (system["role"], user["role"]) == ("system", "user")
    assert "17 в квадрате сколько" in user["content"]
    assert "17 в квадрате сколько" not in system["content"]


async def test_null_cost_from_subscription_route_is_zero():
    llm = AsyncMock(return_value=("289", {"provider": "sub", "cost_usd": None}))
    with patch.object(quick, "chat_async", llm):
        out = await quick.quick_answer("17 в квадрате")
    assert (out.answer, out.cost_usd) == ("289", 0.0)


@pytest.mark.parametrize("result", [
    (f"{QUICK_DECLINE}", {}), ("", {}), LLMCallFailed("busy"), TimeoutError(),
])
async def test_decline_and_failure_return_marker(result):
    llm = AsyncMock(side_effect=result) if isinstance(result, Exception) \
        else AsyncMock(return_value=result)
    with patch.object(quick, "chat_async", llm):
        out = await quick.quick_answer("что такое фотосинтез")
    assert out.answer == QUICK_DECLINE and out.provider is None


async def test_route_dispatches_quick_without_search(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "s")
    answer = AnswerResponse(answer="289", results=[], provider="p", cost_usd=0.0)
    run = AsyncMock()
    with patch.object(search_app, "quick_answer", AsyncMock(return_value=answer)), \
         patch.object(search_app, "run_search", run):
        out = await search_app.search(SearchQuery(q="17²", quick=True), x_internal_secret="s")
    assert out.answer == "289"
    run.assert_not_awaited()
