"""The one console client to the Broker: status table, timeout, size limit, pool, log lines."""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from broker_kit import upstream
from dashboard.console import broker_api
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio
PASSED = {403, 404, 409, 422, 429}


class Counting(httpx.AsyncBaseTransport):
    """An in-memory Broker that counts how often its connections were closed."""

    def __init__(self, handler):
        self.mock = httpx.MockTransport(handler)
        self.closed = 0

    async def handle_async_request(self, request):
        return await self.mock.handle_async_request(request)

    async def aclose(self):
        self.closed += 1


async def refused(**call) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        await broker_api.call("test.call", "GET", "/thing", **call)
    return caught.value


@pytest.mark.parametrize("status", [200, 201])
async def test_success_returns_the_body_unchanged(monkeypatch, status):
    upstream(monkeypatch, lambda _: httpx.Response(status, json={"id": 3, "items": []}))
    assert await broker_api.call("test.call", "GET", "/thing") == {"id": 3, "items": []}


async def test_no_content_is_ok(monkeypatch):
    upstream(monkeypatch, lambda _: httpx.Response(204))
    assert await broker_api.call("test.call", "DELETE", "/thing") == {"ok": True}


@pytest.mark.parametrize("status", [301, 302, 400, 401, 403, 404, 405, 409, 418, 422, 429, 500, 502, 503])
async def test_one_status_table(monkeypatch, caplog, status):
    upstream(monkeypatch, lambda _: httpx.Response(status, text="private-detail",
                                                     headers={"Location": "https://other.invalid"}))
    caplog.set_level(logging.INFO, logger=broker_api.__name__)
    error = await refused()
    if status in PASSED:
        assert (error.status_code, error.detail) == (status, broker_api.ERRORS[status])
    else:
        # A Broker 401 in the browser would read as the end of the owner's own session.
        assert (error.status_code, error.detail) == (503, broker_api.UNAVAILABLE)
    assert f"call=test.call error=refused status={status}" in caplog.text
    assert "private-detail" not in caplog.text and "other.invalid" not in caplog.text


async def test_caller_words_and_own_refusal(monkeypatch):
    upstream(monkeypatch, lambda _: httpx.Response(409, json={"detail": "internal"}))
    error = await refused(words={409: "Обновите список."}, unavailable="Раздел недоступен.")
    assert (error.status_code, error.detail) == (409, "Обновите список.")
    error = await refused(refuse=lambda reply: HTTPException(418, str(reply.json()["detail"])))
    assert (error.status_code, error.detail) == (418, "internal")


@pytest.mark.parametrize("content", [b"{broken", b"\xff\xfe\x00", b"[1, 2]", b"null", b'"text"'])
async def test_broken_or_foreign_body_is_503(monkeypatch, caplog, content):
    upstream(monkeypatch, lambda _: httpx.Response(200, content=content))
    error = await refused(unavailable="Раздел недоступен.")
    assert (error.status_code, error.detail) == (503, "Раздел недоступен.")
    assert "call=test.call error=bad_reply status=200" in caplog.text


async def test_shape_accepts_what_the_caller_expects(monkeypatch):
    upstream(monkeypatch, lambda _: httpx.Response(200, content=b"[1, 2]"))
    assert await broker_api.call("test.call", "GET", "/thing", shape=object) == [1, 2]


async def test_size_limit_is_the_callers(monkeypatch, caplog):
    body = json.dumps({"text": "x" * 100}).encode()
    upstream(monkeypatch, lambda _: httpx.Response(200, content=body))
    assert await broker_api.call("test.call", "GET", "/thing", limit=len(body)) == {"text": "x" * 100}
    error = await refused(limit=len(body) - 1)
    assert error.status_code == 503
    assert "call=test.call error=too_large status=200" in caplog.text
    # an oversized refusal is not read in full either
    upstream(monkeypatch, lambda _: httpx.Response(422, content=b"y" * 50))
    assert (await refused(limit=10)).status_code == 503


async def test_timeout_is_the_callers_and_a_slow_answer_is_503(monkeypatch, caplog):
    seen = []

    def slow(request):
        seen.append(request.extensions["timeout"])
        raise httpx.ReadTimeout("private-detail", request=request)

    upstream(monkeypatch, slow)
    error = await refused(timeout=7)
    assert isinstance(error, broker_api.Slow) and error.status_code == 503
    assert seen[-1]["read"] == 7 and seen[-1]["connect"] == broker_api.CONNECT_TIMEOUT
    await refused()
    assert seen[-1]["read"] == broker_api.TIMEOUT
    assert "call=test.call error=ReadTimeout status=-" in caplog.text
    assert "private-detail" not in caplog.text


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_a_write_is_never_repeated(monkeypatch, failure):
    seen = []

    def down(request):
        seen.append(request)
        raise failure("down", request=request)

    upstream(monkeypatch, down)
    with pytest.raises(HTTPException) as caught:
        await broker_api.call("test.save", "POST", "/thing", {"a": 1})
    assert caught.value.status_code == 503 and len(seen) == 1


async def test_log_has_no_body_key_or_query(monkeypatch, caplog):
    def down(request):
        raise httpx.ConnectError("https://aib.zapleo.com/management/thing?q=secret-query", request=request)

    key = upstream(monkeypatch, down)
    caplog.set_level(logging.INFO, logger=broker_api.__name__)
    with pytest.raises(HTTPException):
        await broker_api.call("test.save", "POST", "/thing", {"token": "secret-body"},
                              params={"q": "secret-query"})
    assert "call=test.save error=ConnectError status=-" in caplog.text
    for private in (key, "secret-body", "secret-query", "/management/thing"):
        assert private not in caplog.text


async def test_not_configured_is_explained_and_logged(monkeypatch, caplog):
    upstream(monkeypatch, lambda _: pytest.fail("no request without a key"))
    monkeypatch.delenv("BROKER_MANAGEMENT_KEY")
    error = await refused()
    assert (error.status_code, error.detail) == (503, broker_api.NOT_CONNECTED)
    assert "call=test.call error=not_configured" in caplog.text


async def test_connection_pool_is_reused_and_closed_on_stop(monkeypatch):
    seen = []

    def broker(request):
        seen.append(request.headers["x-console-key"])
        return httpx.Response(200, json={})

    key = upstream(monkeypatch, broker)
    transport = Counting(broker)
    monkeypatch.setattr(broker_api, "_transport", transport)
    for _ in range(3):
        await broker_api.call("test.call", "GET", "/thing")
    pool = broker_api._held[2]
    await broker_api.call("test.call", "POST", "/thing", {})
    # the old helpers opened and closed a client on every call
    assert broker_api._held[2] is pool and transport.closed == 0
    assert seen == [key] * 4
    await broker_api.close()
    assert transport.closed == 1 and pool.is_closed and broker_api._held is None
    await broker_api.close()  # a second stop is harmless
    await broker_api.call("test.call", "GET", "/thing")
    assert broker_api._held[2] is not pool
