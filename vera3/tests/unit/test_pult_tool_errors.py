"""pult_tools: refusal, bad request, timeout and failure are told apart, without internals."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from vera_mcp import pult_tools
from vera_mcp.auth import REALM_SCOPE_KEY, VERA_REALM

pytestmark = pytest.mark.asyncio
CHECK = "Перед повторной правкой проверьте результат."
INVALID = "Пульт отклонил запрос. Сверьте операцию и параметры с pult_catalog."
SIGNATURE = "signature-not-for-logs"
PRIVATE = "body-value-not-for-logs"
# A made-up key in the shape of an API key. It is joined at run time: the secrets gate of CI
# scans the diff and must not see a key-like literal.
FAKE_KEY = "sk" + "-" + "abcdefghijklmnopqrstuvwxyz" + "0123456789"


@pytest.fixture
def pult(monkeypatch):
    state = SimpleNamespace(reply=None)

    async def send(self, request: httpx.Request) -> httpx.Response:
        reply = state.reply
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return await reply(request)
        return reply

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(pult_tools, "client_of", lambda ctx: "claude")
    monkeypatch.setattr(pult_tools, "encode_call", lambda actor, payload, seat: (b"{}", SIGNATURE))
    return state


def _ctx() -> SimpleNamespace:
    request = SimpleNamespace(scope={REALM_SCOPE_KEY: VERA_REALM})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


def _req() -> httpx.Request:
    return httpx.Request("POST", "http://dashboard:8000/x")


async def _error(operation: str = "POST studio/settings/{key}") -> str:
    with pytest.raises(ToolError) as failed:
        await pult_tools.pult_call(_ctx(), operation, body={"value": PRIVATE})
    return str(failed.value)


@pytest.mark.parametrize("reply,text,edit_check", [
    (httpx.Response(403, json={"detail": "Forbidden"}), "Пульт отказал в доступе.", False),
    (httpx.Response(401), "Пульт отказал в доступе.", False),
    (httpx.Response(422, json={"detail": [{"loc": ["body"], "msg": "x"}]}), INVALID, False),
    (httpx.Response(404), INVALID, False),
    (httpx.ReadTimeout("slow", request=_req()), "Пульт не ответил вовремя.", True),
    (httpx.Response(503, text="Traceback /app/x.py"), "Сбой Пульта.", True),
    (httpx.Response(200, text="not json"), "Сбой Пульта.", True),
    (httpx.Response(200, json=["list"]), "Сбой Пульта.", True),
    (httpx.RemoteProtocolError("cut", request=_req()), "Сбой Пульта.", True),
    (httpx.ConnectError("down", request=_req()), "Пульт недоступен, запрос не отправлен.", False),
])
async def test_each_failure_has_its_own_text(pult, caplog, reply, text, edit_check):
    pult.reply = reply
    with caplog.at_level(logging.WARNING, logger=pult_tools.__name__):
        edit = await _error()
        read = await _error("GET studio/settings")
    assert edit == text + (" " + CHECK if edit_check else "")
    assert read == text  # an advice to check a result is only for edits
    assert "tool=pult_call" in caplog.text and "reason=" in caplog.text
    for private in (PRIVATE, SIGNATURE, "studio/settings", "Traceback", "slow", "down"):
        assert private not in caplog.text


async def test_a_plain_refusal_text_is_passed_and_internals_are_not(pult):
    pult.reply = httpx.Response(403, json={"detail": "Клиент не в списке PULT_MCP_CLIENTS."})
    assert await _error() == ("Пульт отказал в доступе. "
                              "Ответ Пульта: Клиент не в списке PULT_MCP_CLIENTS.")
    for detail in ("Traceback (most recent call last): File /app/x.py",
                   "see http://dashboard:8000/x",
                   "token " + FAKE_KEY, "x" * 300):
        pult.reply = httpx.Response(422, json={"detail": detail})
        assert await _error() == INVALID


async def test_success_and_catalog(pult):
    pult.reply = httpx.Response(200, json={"ok": True, "status": 200})
    assert await pult_tools.pult_call(_ctx(), "GET agents") == {"ok": True, "status": 200}
    pult.reply = httpx.ReadTimeout("slow", request=_req())
    with pytest.raises(ToolError) as failed:
        await pult_tools.pult_catalog(_ctx(), search="agents")
    assert str(failed.value) == "Пульт не ответил вовремя."


async def test_cancel_is_not_swallowed(pult):
    started = asyncio.Event()

    async def stuck(_request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    pult.reply = stuck
    task = asyncio.create_task(pult_tools.pult_call(_ctx(), "POST agents/assign"))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
