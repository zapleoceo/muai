"""Остановка до смены версии сохраняет исправное слияние."""
from __future__ import annotations

import httpx
import pytest
from test_office_auto_release import (
    MERGE,
    _card,
    _merged,
    _ticks,
    hub,
)
from vera_shared.office.auto_release.config import RULES
from vera_shared.office.auto_release.github import GitHub

__all__ = ["hub"]
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("code", [15, 17, 22])
async def test_stopped_deploy_retries_then_returns_without_revert(sqlite_db, hub, code) -> None:
    hub.deploy_code = code
    run = await _merged(sqlite_db, hub)
    await _ticks(hub, 2)
    assert hub.calls == ["merge", "retry"]
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    card = await _card(sqlite_db)
    assert hub.calls == ["merge", "retry"]
    assert card.status == "open" and card.lease_holder is None
    assert f"код {code}" in card.note and "Слияние сохранено" in card.note
    assert "git revert" not in card.note


async def test_stopped_deploy_successful_retry_closes(sqlite_db, hub) -> None:
    hub.deploy_code = 22
    run = await _merged(sqlite_db, hub)
    await hub.tick()
    run.update(status="completed", conclusion="success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"
    assert hub.calls == ["merge", "retry"]


async def test_failed_retry_after_stop_can_prove_code_broken(sqlite_db, hub) -> None:
    hub.deploy_code = 22
    run = await _merged(sqlite_db, hub)
    await hub.tick()
    hub.deploy_code = 12
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    assert hub.calls == ["merge", "retry", "revert"]


async def test_stopped_neighbour_is_retried_without_blame(sqlite_db, hub) -> None:
    hub.deploy_code = 15
    await _merged(sqlite_db, hub)
    hub.runs[-1]["head_sha"] = "e" * 40
    hub.deploy("failure", MERGE)
    await hub.tick()
    assert hub.calls == ["merge", "retry"]


async def test_stopped_deploy_without_retry_right_preserves_merge(sqlite_db, hub) -> None:
    hub.deploy_code, hub.retry_answer = 22, 403
    await _merged(sqlite_db, hub)
    await hub.tick()
    card = await _card(sqlite_db)
    assert hub.calls == ["merge", "retry"]
    assert "Слияние сохранено" in card.note and "GitHub не дал" in card.note
    assert "git revert" not in card.note


@pytest.mark.parametrize("code", [12, 18, 21, 255])
async def test_other_codes_keep_existing_revert(sqlite_db, hub, code) -> None:
    hub.deploy_code = code
    run = await _merged(sqlite_db, hub)
    await hub.tick()
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    assert hub.calls == ["merge", "retry", "revert"]


@pytest.mark.parametrize(("repo", "step", "codes", "expected"), [
    ("muai", "Trigger restricted deploy", "22", True),
    ("muai", "Trigger restricted deploy", "22,12", False),
    ("muai", "Trigger restricted deploy", "", False),
    ("muai", "Build", "22", False),
    ("AIbroker", "Trigger restricted deploy", "22", False),
])
async def test_stop_requires_unambiguous_muai_deploy_evidence(repo, step, codes, expected) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": 9, "steps": [
                {"name": step, "conclusion": "failure"}]}]})
        assert request.url.path.endswith("/jobs/9/logs")
        return httpx.Response(200, text="\n".join(
            f"2026-12-29T22:00:00Z ##[error]Process completed with exit code {code}."
            for code in codes.split(",") if code))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await GitHub(client).stopped_before_deploy(RULES[repo], {"id": 1})
    assert bool(result) is expected
