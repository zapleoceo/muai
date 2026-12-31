"""Запуск: наружу уходит только номер карточки, повтора при неясном ответе нет."""
from __future__ import annotations

from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from vera_shared.office import cloud_launchers, cloud_pickup
from vera_shared.office import cloud_pickup_repo as repo
from vera_shared.office.cloud_launchers import Launcher, Reply

pytestmark = pytest.mark.asyncio
CLAUDE = Launcher("Claude", "claude", "trig_TEST", "private-token")
URL = "https://api.anthropic.com/v1/claude_code/routines/trig_TEST/fire"


@pytest.fixture
def office(monkeypatch):
    monkeypatch.setattr(repo, "expire", AsyncMock())
    monkeypatch.setattr(repo, "launch_waiting", AsyncMock(return_value=False))
    monkeypatch.setattr(repo, "candidates", AsyncMock(return_value=["card-42", "card-43"]))
    monkeypatch.setattr(repo, "reserve", AsyncMock(return_value="Claude"))
    monkeypatch.setattr(repo, "outcome", AsyncMock())
    monkeypatch.setattr(cloud_launchers, "load", AsyncMock(return_value=[CLAUDE]))
    fire = AsyncMock(return_value=Reply(200, "session_01"))
    monkeypatch.setattr(cloud_launchers, "fire", fire)
    return fire


@pytest.mark.parametrize("reply,state,session", [
    (Reply(200, "session_01"), "accepted", "session_01"), (Reply(202), "accepted", None),
    (Reply(401), "refused", None), (Reply(429), "refused", None),
    (httpx.ReadTimeout("private"), "unknown", None),
])
async def test_one_call_per_pass_with_only_card_id(office, reply, state, session):
    office.side_effect = [reply]
    await cloud_pickup.pickup_pass()
    office.assert_awaited_once_with(CLAUDE, "card-42")
    link = "https://claude.ai/code/session_01" if session else None
    repo.outcome.assert_awaited_once_with("main", "card-42", state, session, link)


async def test_no_record_waiting_launch_or_lost_reservation_makes_no_call(office):
    cloud_launchers.load.return_value = []
    await cloud_pickup.pickup_pass()
    cloud_launchers.load.return_value = [CLAUDE]
    repo.launch_waiting.return_value = True
    await cloud_pickup.pickup_pass()
    repo.candidates.assert_not_awaited()
    repo.launch_waiting.return_value = False
    repo.reserve.return_value = None
    await cloud_pickup.pickup_pass()
    assert repo.reserve.await_count == 2
    office.assert_not_awaited()


@pytest.mark.parametrize("answer,session", [
    ({"claude_code_session_id": "session_01ABC"}, "session_01ABC"),
    ({"claude_code_session_id": "session_1/../evil"}, None), ({}, None), ([], None), ("не JSON", None),
])
async def test_session_number_comes_from_the_answer(monkeypatch, answer, session):
    reply = httpx.Response(200, text=answer) if isinstance(answer, str) else httpx.Response(200, json=answer)
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return reply

    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)))
    assert await cloud_launchers.fire(CLAUDE, "card-42") == Reply(200, session)
    assert str(sent[0].url) == URL and len(sent) == 1
    assert sent[0].headers["authorization"] == "Bearer private-token" and b"card-42" in sent[0].content
    assert "private-token" not in repr(CLAUDE)
