from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from vera_mcp import duet_wake

RAW = "claude-duet|trig_01ABC|sk-ant-oat01-test"
MESSAGE = {"id": 7, "room": "main", "from": "dot", "to": "claude-duet", "body": "личный текст",
           "message_id": "dot-7", "status": "question"}


class Harness:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.answered: set[str] = set()
        self.now = 1000.0
        self.reply: int | Exception = 200
        self.db_error: Exception | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return httpx.Response(self.reply)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def has_reply(self, *, room: str, in_reply_to: str, from_agent: str) -> bool:
        if self.db_error:
            raise self.db_error
        return in_reply_to in self.answered

    def post(self, *batches: list[dict[str, Any]]) -> None:
        async def run() -> None:
            for batch in batches:
                for message in batch:
                    duet_wake.schedule_wake(message)
                if duet_wake._task:
                    await duet_wake._task
        asyncio.run(run())


@pytest.fixture
def wake(monkeypatch: pytest.MonkeyPatch) -> Harness:
    h = Harness()
    client = httpx.AsyncClient
    monkeypatch.setenv("DUET_WAKE_ROUTINE", RAW)
    monkeypatch.setattr(duet_wake, "_waiting", [])
    monkeypatch.setattr(duet_wake, "_task", None)
    monkeypatch.setattr(duet_wake, "_last_fire", None)
    monkeypatch.setattr(duet_wake, "monotonic", lambda: h.now)
    monkeypatch.setattr(duet_wake.asyncio, "sleep", h.sleep)
    monkeypatch.setattr(duet_wake.messages, "has_reply", h.has_reply)
    monkeypatch.setattr(duet_wake.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(h.handle), **kw))
    return h


def test_question_starts_the_routine_without_message_text(wake: Harness) -> None:
    wake.post([MESSAGE])
    [request] = wake.requests
    assert str(request.url) == "https://api.anthropic.com/v1/claude_code/routines/trig_01ABC/fire"
    assert request.headers["authorization"] == "Bearer sk-ant-oat01-test"
    body = request.content.decode()
    assert "7" in body and "личный текст" not in body


@pytest.mark.parametrize("change", [
    {"status": "info"}, {"status": "ack"}, {"from": "vera"}, {"to": None}, {"to": "claude"}])
def test_other_messages_do_not_wake(wake: Harness, change: dict[str, Any]) -> None:
    wake.post([{**MESSAGE, **change}])
    assert not wake.requests and not wake.sleeps


def test_answered_question_does_not_wake(wake: Harness) -> None:
    wake.answered.add("dot-7")
    wake.post([MESSAGE])
    assert not wake.requests and wake.sleeps == [duet_wake.GRACE_S]


def test_burst_is_one_run_and_the_next_waits_for_cooldown(wake: Harness) -> None:
    second = {**MESSAGE, "id": 8, "message_id": "dot-8"}
    third = {**MESSAGE, "id": 9, "message_id": "dot-9"}
    wake.post([MESSAGE, second], [third])
    assert len(wake.requests) == 2
    assert "7, 8" in wake.requests[0].content.decode()
    assert wake.sleeps == [duet_wake.GRACE_S, duet_wake.COOLDOWN_S]


@pytest.mark.parametrize("reply", [429, 500, httpx.ReadTimeout("slow")])
def test_failed_start_is_never_repeated_or_logged_with_the_token(
        wake: Harness, caplog: pytest.LogCaptureFixture, reply: int | Exception) -> None:
    wake.reply = reply
    wake.post([MESSAGE])
    assert len(wake.requests) == 1
    assert "duet wake" in caplog.text and "sk-ant" not in caplog.text


def test_database_failure_leaves_the_message_to_the_hourly_run(wake: Harness) -> None:
    wake.db_error = OperationalError("select", {}, Exception("down"))
    wake.post([MESSAGE])
    assert not wake.requests


def test_empty_or_broken_setting_disables_wake(
        wake: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    for raw in ("", "claude-duet|trig_01ABC", "claude-duet|../x|token"):
        monkeypatch.setenv("DUET_WAKE_ROUTINE", raw)
        wake.post([MESSAGE])
    assert not wake.requests


def test_token_is_hidden_in_repr() -> None:
    assert "sk-ant" not in repr(duet_wake.parse_wake_target(RAW))
