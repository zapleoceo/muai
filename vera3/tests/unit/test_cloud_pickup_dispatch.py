"""Dispatch contract: only card ID leaves the server, no uncertain retry."""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from vera_shared import duet_wake
from vera_shared.office import cloud_pickup
from vera_shared.office import cloud_pickup_repo as repo

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("reply,state", [
    (200, "accepted"), (202, "accepted"), (401, "refused"),
    (429, "refused"), (httpx.ReadTimeout("private"), "unknown"),
])
async def test_one_call_with_only_card_id(monkeypatch, reply, state):
    target = duet_wake.WakeTarget("claude-duet", "trig_TEST", "private-token")
    monkeypatch.setattr(duet_wake, "current_setting", AsyncMock(
        return_value=duet_wake.WakeSetting(target, "console")))
    monkeypatch.setattr(repo, "expire", AsyncMock())
    monkeypatch.setattr(repo, "candidates", AsyncMock(return_value=["card-42"]))
    monkeypatch.setattr(repo, "reserve", AsyncMock(return_value=True))
    result = AsyncMock()
    monkeypatch.setattr(repo, "outcome", result)
    fire = AsyncMock(**({"side_effect": reply} if isinstance(reply, Exception)
                        else {"return_value": reply}))
    monkeypatch.setattr(duet_wake, "fire", fire)
    await cloud_pickup.pickup_pass()
    fire.assert_awaited_once_with(target, "card-42")
    result.assert_awaited_once_with("main", "card-42", state)
    duet_wake.current_setting.assert_awaited_once_with(secret=repo.SECRET)


async def test_no_setting_or_lost_reservation_makes_no_call(monkeypatch):
    monkeypatch.setattr(repo, "expire", AsyncMock())
    monkeypatch.setattr(duet_wake, "current_setting", AsyncMock(return_value=None))
    candidates = AsyncMock(return_value=["card"])
    monkeypatch.setattr(repo, "candidates", candidates)
    monkeypatch.setattr(repo, "reserve", AsyncMock(return_value=False))
    fire = AsyncMock()
    monkeypatch.setattr(duet_wake, "fire", fire)
    await cloud_pickup.pickup_pass()
    candidates.assert_not_awaited()
    duet_wake.current_setting.return_value = duet_wake.WakeSetting(
        duet_wake.WakeTarget("claude-duet", "trig_TEST", "private"), "console")
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()


async def test_slow_web_call_does_not_delay_other_cards(monkeypatch):
    import asyncio

    target = duet_wake.WakeTarget("claude-duet", "trig_TEST", "private-token")
    monkeypatch.setattr(duet_wake, "current_setting", AsyncMock(
        return_value=duet_wake.WakeSetting(target, "console")))
    monkeypatch.setattr(repo, "expire", AsyncMock())
    monkeypatch.setattr(repo, "candidates", AsyncMock(return_value=["slow", "fast"]))
    monkeypatch.setattr(repo, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(repo, "outcome", AsyncMock())
    second = asyncio.Event()

    async def fire(target, task_id):
        if task_id == "slow":
            await asyncio.wait_for(second.wait(), 1)
        else:
            second.set()
        return 200

    monkeypatch.setattr(duet_wake, "fire", fire)
    await cloud_pickup.pickup_pass()
    assert repo.outcome.await_count == 2
