from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from vera_mcp import duet_wake

RAW = "claude-duet|trig_01ABC|sk-ant-oat01-test"
MESSAGE = {"id": 7, "room": "main", "from": "dot", "to": "claude-duet", "body": "личный текст",
           "message_id": "dot-7", "status": "question"}


class Harness:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply: int | Exception = 200

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return httpx.Response(self.reply)

    def post(self, *messages: dict[str, Any]) -> None:
        async def run() -> None:
            for message in messages:
                duet_wake.schedule_wake(message)
            await asyncio.gather(*duet_wake._pending)
        asyncio.run(run())


@pytest.fixture
def wake(monkeypatch: pytest.MonkeyPatch) -> Harness:
    h = Harness()
    client = httpx.AsyncClient
    monkeypatch.setenv("DUET_WAKE_ROUTINE", RAW)
    monkeypatch.setattr(duet_wake.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(h.handle), **kw))
    return h


def test_question_starts_the_routine_without_message_text(wake: Harness) -> None:
    wake.post(MESSAGE)
    [request] = wake.requests
    assert str(request.url) == "https://api.anthropic.com/v1/claude_code/routines/trig_01ABC/fire"
    assert request.headers["authorization"] == "Bearer sk-ant-oat01-test"
    body = request.content.decode()
    assert "7" in body and "личный текст" not in body


def test_each_message_wakes_at_once(wake: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_waiting(_: float) -> None:
        raise AssertionError("wake must not wait")

    monkeypatch.setattr(duet_wake.asyncio, "sleep", no_waiting)
    wake.post(MESSAGE, {**MESSAGE, "id": 8, "message_id": "dot-8"})
    assert len(wake.requests) == 2


@pytest.mark.parametrize("change", [
    {"status": "info"}, {"status": "ack"}, {"from": "vera"}, {"to": None}, {"to": "claude"}])
def test_other_messages_do_not_wake(wake: Harness, change: dict[str, Any]) -> None:
    wake.post({**MESSAGE, **change})
    assert not wake.requests


@pytest.mark.parametrize("reply", [429, 500, httpx.ReadTimeout("slow")])
def test_failed_start_is_never_repeated_or_logged_with_the_token(
        wake: Harness, caplog: pytest.LogCaptureFixture, reply: int | Exception) -> None:
    wake.reply = reply
    wake.post(MESSAGE)
    assert len(wake.requests) == 1
    assert "duet wake" in caplog.text and "sk-ant" not in caplog.text


def test_empty_or_broken_setting_disables_wake(
        wake: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    for raw in ("", "claude-duet|trig_01ABC", "claude-duet|../x|token"):
        monkeypatch.setenv("DUET_WAKE_ROUTINE", raw)
        wake.post(MESSAGE)
    assert not wake.requests


def test_token_is_hidden_in_repr() -> None:
    assert "sk-ant" not in repr(duet_wake.parse_wake_target(RAW))
