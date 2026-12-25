"""Assignments use registered prompts and cannot call arbitrary operations."""
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import employee_tasks as tasks
from vera_shared.search_client import SEARCH_DEADLINE_S

pytestmark = pytest.mark.asyncio
_URL = "/console/api/agents/assign"


async def test_choose_and_run_once_with_private_history(sqlite_db, monkeypatch):
    mock = AsyncMock(side_effect=[('{"tool":"translate","reason":"В запросе нужен перевод"}', {}), ("Hello!", {})])
    monkeypatch.setattr(tasks, "chat_async_via_broker", mock)
    app = console_app()
    body = {"task": "Переведи на английский слово привет"}
    async with client(app, signed_in=False) as guest:
        assert (await guest.post(_URL, json=body)).status_code == 401
    mock.assert_not_awaited()
    async with client(app) as owner:
        reply = await owner.post(_URL, json=body)
        assert reply.status_code == 200
        assert reply.json()["result"] == "Hello!"
        assert reply.json()["role"] == "translator"
        assert [c.kwargs["agent"] for c in mock.await_args_list] == ["choose-tool", "translate"]
        history = await owner.get("/console/api/agents/activity")
        assert history.json()["broker"][0]["agent"] == "translate"
        assert "привет" not in history.text and "Hello" not in history.text


@pytest.mark.parametrize("choice", ["draft", "unknown", "https://example.invalid", "translate"])
async def test_wrong_tool_for_search_rejected(sqlite_db, monkeypatch, choice):
    mock = AsyncMock(return_value=('{"tool":"' + choice + '","reason":"test"}', {}))
    monkeypatch.setattr(tasks, "chat_async_via_broker", mock)
    execute = AsyncMock()
    monkeypatch.setattr(tasks, "_execute", execute)
    async with client(console_app()) as owner:
        response = await owner.post(_URL, json={"role": "investigator", "task": "найди запись"})
        assert response.status_code == 503
        execute.assert_not_awaited()


async def test_direct_translator_skips_routing(sqlite_db, monkeypatch):
    mock = AsyncMock(return_value=("Добрый день!", {}))
    monkeypatch.setattr(tasks, "chat_async_via_broker", mock)
    async with client(console_app()) as owner:
        assert (await owner.post(_URL, json={"role": "translator", "task": "  "})).status_code == 422
        answer = await owner.post(_URL, json={"role": "translator", "task": "На русский: Hello"})
        assert answer.json()["result"] == "Добрый день!"
        assert mock.await_count == 1 and mock.await_args.kwargs["agent"] == "translate"


@pytest.mark.parametrize("tool,quick,agent", [("search-quick", True, False),
                                             ("search", False, False), ("agent-loop", False, True)])
async def test_existing_search_modes(tool, quick, agent, monkeypatch):
    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"answer": "Ответ"}

    mock = AsyncMock(return_value=Reply())
    monkeypatch.setattr(tasks.httpx.AsyncClient, "post", mock)
    assert await tasks._execute(tool, "запрос") == "Ответ"
    assert mock.await_args.kwargs["json"] == {"q": "запрос", "use_agent": agent, "quick": quick}


async def test_search_client_outwaits_the_server(monkeypatch):
    waits = []

    class Client:
        def __init__(self, *, timeout):
            waits.append(timeout)

        async def __aenter__(self):
            raise RuntimeError("stop")

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(tasks.httpx, "AsyncClient", Client)
    with pytest.raises(RuntimeError):
        await tasks._execute("search", "запрос")
    assert waits[0] > SEARCH_DEADLINE_S
