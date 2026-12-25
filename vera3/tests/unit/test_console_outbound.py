"""PLT-13: сбой обращения пульта наружу виден в журнале с причиной, без тела и секретов, повторы свёрнуты."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from broker_kit import upstream
from dashboard.console import (
    agent_connectors,
    agent_prompts,
    agents_screen,
    broker_api,
    broker_resources,
    connector_guard,
    outbound,
    receiver_socket,
    sniffer,
)
from fastapi import HTTPException, Response
from vera_shared.db.engine import get_session
from vera_shared.llm import agent_registry

pytestmark = pytest.mark.asyncio
TOKEN = "fixture-hub-token"
BODY = "fixture-private-body"


class Clock:
    """Время для свёртки повторов: тест сам двигает его вперёд."""

    def __init__(self) -> None:
        self.at = 1000.0

    def __call__(self) -> float:
        return self.at


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(outbound, "_clock", fake)
    return fake


def lines(caplog, module) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == module.__name__]


async def test_note_writes_service_kind_status_and_duration(caplog, clock):
    caplog.set_level(logging.WARNING, logger=outbound.__name__)
    started = outbound.now()
    clock.at += 0.25
    assert outbound.note("svc call failed", error="ReadTimeout", status=None, started=started,
                         tool="overview", action="read")
    assert lines(caplog, outbound) == [
        "svc call failed tool=overview action=read error=ReadTimeout status=- ms=250 repeats=0"]


async def test_same_failure_is_folded_and_reported_rarely(caplog, clock):
    caplog.set_level(logging.WARNING, logger=outbound.__name__)
    for _ in range(5):
        outbound.note("svc call failed", error="HTTPStatusError", status=401, tool="overview")
    # другой код или другая служба — уже другой сбой, пишется сразу
    outbound.note("svc call failed", error="HTTPStatusError", status=500, tool="overview")
    outbound.note("svc call failed", error="HTTPStatusError", status=401, tool="inventory")
    assert len(lines(caplog, outbound)) == 3
    clock.at += outbound.REPEAT_EVERY_S - 1
    outbound.note("svc call failed", error="HTTPStatusError", status=401, tool="overview")
    assert len(lines(caplog, outbound)) == 3
    clock.at += 1
    outbound.note("svc call failed", error="HTTPStatusError", status=401, tool="overview")
    written = lines(caplog, outbound)
    assert len(written) == 4
    assert written[-1].endswith("tool=overview error=HTTPStatusError status=401 ms=- repeats=5")


async def test_watch_logs_once_and_passes_the_failure_on(caplog, clock):
    caplog.set_level(logging.WARNING, logger=outbound.__name__)
    with pytest.raises(ValueError, match=BODY):
        async with outbound.watch("outer failed", service="a"), outbound.watch("inner failed", service="b"):
            raise ValueError(BODY)
    assert lines(caplog, outbound) == ["inner failed service=b error=ValueError status=- ms=0 repeats=0"]
    already = outbound.noted(HTTPException(503, BODY))
    with pytest.raises(HTTPException):
        async with outbound.watch("outer failed", service="a"):
            raise already
    assert len(lines(caplog, outbound)) == 1 and BODY not in caplog.text


def _hub(monkeypatch, reply) -> None:
    real = httpx.AsyncClient
    monkeypatch.setenv("SNIFFER_OWNER_HUB_TOKEN", TOKEN)
    monkeypatch.setattr(sniffer.httpx, "AsyncClient",
                        lambda **kw: real(**kw, transport=httpx.MockTransport(reply)))


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(f"{request.url}?token={TOKEN}", request=request)


SNIFFER_CASES = {
    "timeout": (_timeout, "error=ReadTimeout status=-"),
    "unauthorized": (lambda _: httpx.Response(401, text=BODY), "error=HTTPStatusError status=401"),
    "broken": (lambda _: httpx.Response(200, content=b"{" + BODY.encode()), "error=JSONDecodeError status=-"),
    "foreign": (lambda _: httpx.Response(200, json={"error": {"message": BODY}}), "error=InvalidReply status=200"),
}


@pytest.mark.parametrize("case", list(SNIFFER_CASES))
async def test_each_sniffer_failure_is_one_line_without_secret_or_body(monkeypatch, caplog, case):
    reply, expected = SNIFFER_CASES[case]
    _hub(monkeypatch, reply)
    caplog.set_level(logging.WARNING, logger=sniffer.__name__)
    for _ in range(3):
        with pytest.raises(HTTPException) as failure:
            await sniffer._call("overview", {"phone": BODY})
        assert (failure.value.status_code, failure.value.detail) == (503, sniffer._UNAVAILABLE)
    written = lines(caplog, sniffer)
    assert len(written) == 1, written  # повторы свёрнуты
    assert f"sniffer call failed tool=overview {expected} ms=" in written[0]
    for private in (TOKEN, BODY, "mcp-hub"):
        assert private not in caplog.text


async def test_sniffer_settings_with_a_foreign_reply_are_logged(monkeypatch, caplog):
    monkeypatch.setattr(sniffer, "_call", AsyncMock(return_value={"private_key": BODY}))
    with pytest.raises(HTTPException) as failure:
        await sniffer.agent_settings()
    assert failure.value.status_code == 503
    assert "tool=agent_settings error=InvalidReply" in caplog.text and BODY not in caplog.text


async def test_receiver_repeats_are_folded(monkeypatch, caplog):
    real = httpx.AsyncClient
    monkeypatch.setattr(receiver_socket.httpx, "AsyncClient",
                        lambda **kw: real(**{**kw, "transport": httpx.MockTransport(
                            lambda _: httpx.Response(401, text=BODY))}))
    caplog.set_level(logging.WARNING, logger=receiver_socket.__name__)
    for _ in range(4):
        with pytest.raises(HTTPException):
            await receiver_socket.ask("/run/fixture.sock", "status", {"code": BODY}, name="WhatsApp")
    written = lines(caplog, receiver_socket)
    assert len(written) == 1
    assert "receiver=WhatsApp action=status error=HTTPStatusError status=401 ms=" in written[0]
    assert BODY not in caplog.text and "fixture.sock" not in caplog.text


async def test_connector_receiver_deadline_is_logged_with_duration_and_folded(monkeypatch, caplog):
    monkeypatch.setattr(connector_guard, "RECEIVER_DEADLINE", 0.01)

    async def hang():
        await asyncio.sleep(5)

    for _ in range(3):
        assert await connector_guard.receiver("whatsapp", hang, {"state": "unknown"}) == {"state": "unknown"}
    written = lines(caplog, connector_guard)
    assert len(written) == 1 and "source=whatsapp error=TimeoutError status=- ms=" in written[0]
    assert "ms=-" not in written[0]


async def test_prompts_screen_logs_each_unavailable_project_once(sqlite_db, monkeypatch, caplog):
    monkeypatch.setattr(agent_registry, "list_agents", AsyncMock(side_effect=ValueError(BODY)))
    _hub(monkeypatch, lambda _: httpx.Response(401, text=BODY))
    caplog.set_level(logging.WARNING)
    page = await agent_prompts.prompts(Response())
    assert page == {"items": [], "unavailable": ["vera", "sniffer"]}  # ответ экрану прежний
    assert "agent list failed project=vera error=ValueError" in caplog.text
    assert "sniffer call failed tool=broker_agents error=HTTPStatusError status=401" in caplog.text
    # сбой Sniffer уже записан нижним вызовом: второй строки про него нет
    assert "project=sniffer" not in caplog.text
    assert BODY not in caplog.text and TOKEN not in caplog.text


async def test_prompts_screen_logs_a_deadline(monkeypatch, caplog):
    monkeypatch.setattr(sniffer, "_call", AsyncMock(side_effect=TimeoutError))
    monkeypatch.setattr(agent_registry, "list_agents", AsyncMock(return_value=[]))
    page = await agent_prompts.prompts(Response())
    assert page["unavailable"] == ["vera", "sniffer"]
    assert "agent list failed project=sniffer error=TimeoutError" in caplog.text
    assert "agent list failed project=vera error=ValueError" in caplog.text


async def test_prompt_save_with_a_foreign_reply_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(sniffer, "_call", AsyncMock(return_value={"id": "other", "private": BODY}))
    body = agent_prompts.Update(project="sniffer", id="finance", prompt=BODY, expected_version=1)
    with pytest.raises(HTTPException) as failure:
        await agent_prompts.save_update(body)
    assert failure.value.status_code == 503
    assert "agent prompt save failed project=sniffer error=InvalidReply" in caplog.text
    assert BODY not in caplog.text


async def test_connector_rights_log_why_sniffer_is_unavailable(monkeypatch, caplog):
    monkeypatch.setattr(sniffer, "_call", AsyncMock(return_value={"items": [{"id": "x", "private": BODY}]}))
    assert await agent_connectors._remote() == ({}, ["sniffer"])
    assert "agent list failed project=sniffer error=ValidationError" in caplog.text
    assert BODY not in caplog.text


async def test_agents_screen_dispatcher_failure_is_logged(sqlite_db, monkeypatch, caplog):
    async def broken(*_args):
        raise RuntimeError(BODY)

    monkeypatch.setattr(agents_screen, "dispatcher_card", broken)
    async with get_session() as s:
        card = await agents_screen._dispatcher(s, datetime(2026, 12, 25))
    assert card.available is False
    assert "agents screen source failed source=dispatcher error=RuntimeError" in caplog.text
    assert BODY not in caplog.text


async def test_broker_resources_failures_are_folded_with_duration(monkeypatch, caplog):
    upstream(monkeypatch, lambda _: httpx.Response(401, text=BODY))
    caplog.set_level(logging.WARNING, logger=broker_api.__name__)
    for _ in range(3):
        with pytest.raises(HTTPException) as failure:
            await broker_resources.providers()
        assert (failure.value.status_code, failure.value.detail) == (503, broker_resources._UNAVAILABLE)
    written = lines(caplog, broker_api)
    assert len(written) == 1
    assert "call=resources.providers error=refused status=401 ms=" in written[0]
    assert BODY not in caplog.text
