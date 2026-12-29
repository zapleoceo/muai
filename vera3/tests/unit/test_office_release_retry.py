"""A green hand-in stays in the release queue while its configured recipient is offline."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_office_broker_ci import (  # noqa: F401
    BASE,
    OWNER,
    PRINCIPAL,
    _card,
    _handed_in,
    _look,
    _messages,
    env,
    github,
    pickup,
)
from test_office_release_queue import _grant, _hold, _review, _snapshot
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.executors import broker_ci, broker_release, broker_release_retry
from vera_shared.office.executors.broker_ci import CiWatch
from vera_shared.room import release_queue

pytestmark = pytest.mark.asyncio


async def _offline(db, hub, monkeypatch) -> None:
    monkeypatch.setenv(broker_release.OWNER_ENV, OWNER)

    async def target(_project: str) -> tuple[None, str]:
        return None, f"Выпуск никому не передан: {OWNER} сейчас не на связи"

    monkeypatch.setattr(broker_ci, "release_target", target)
    await _handed_in(db)
    hub.ci("success")
    await _look(hub)
    assert await _messages(db) == []
    assert release_queue.who(await _card(db)).startswith(release_queue.NOBODY)


async def _live(_session: AsyncSession, _owner: str) -> bool:
    return True


async def test_retry_names_same_release_owner_once(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _offline(sqlite_db, github, monkeypatch)
    await _grant(OWNER, PRINCIPAL)
    monkeypatch.setattr(broker_release_retry, "owner_live", _live)
    before = await _card(sqlite_db)
    await _look(github)
    await _look(github)
    (request,) = await _messages(sqlite_db)
    card = await _card(sqlite_db)
    assert request.message_id == "office-release:101" and request.to_agent == OWNER
    assert card.waiting_until > before.waiting_until and release_queue.who(card) == OWNER
    assert card.lease_holder is None and card.fencing_token == before.fencing_token
    assert card.responsible == before.responsible and github.merges == 0
    async with sqlite_db() as s:
        retries = await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.data["action"].as_string() == broker_release_retry.RETRIED))
        assert len(retries.all()) == 1


@pytest.mark.parametrize("block", ["draft", "closed", "moved", "paused", "revoked"])
async def test_release_retry_respects_live_pr_and_card(sqlite_db, pickup, github, monkeypatch, block) -> None:  # noqa: F811
    await _offline(sqlite_db, github, monkeypatch)
    await _grant(PRINCIPAL, *(() if block == "revoked" else (OWNER,)))
    monkeypatch.setattr(broker_release_retry, "owner_live", _live)
    if block == "draft":
        github.draft = True
    elif block == "closed":
        github.state = "closed"
    elif block == "moved":
        github.head = "c" * 40
    elif block == "paused":
        await _hold(sqlite_db, "pause")
    before = await _card(sqlite_db)
    await _look(github)
    card = await _card(sqlite_db)
    assert await _messages(sqlite_db) == []
    assert card.waiting_reason == before.waiting_reason and card.waiting_until == before.waiting_until


async def test_green_draft_is_not_handed_over(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci("success")
    github.draft = True
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert not release_queue.queued(await _card(sqlite_db))

    github.draft = False
    await _look(github)
    assert release_queue.who(await _card(sqlite_db)) == OWNER


@pytest.mark.parametrize(("pr", "base"), [(834, BASE), (833, "d" * 40)], ids=["different-pr", "different-base"])
async def test_retry_requires_ci_linked_to_original_pr_and_base(
        sqlite_db, pickup, github, monkeypatch, pr, base) -> None:  # noqa: F811
    await _offline(sqlite_db, github, monkeypatch)
    await _grant(OWNER, PRINCIPAL)
    monkeypatch.setattr(broker_release_retry, "owner_live", _live)
    github.runs.clear()
    github.ci("success", pr=pr, base=base)
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert release_queue.who(await _card(sqlite_db)).startswith(release_queue.NOBODY)


async def test_review_returns_work_before_release_is_retried(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _offline(sqlite_db, github, monkeypatch)
    await _grant(OWNER, PRINCIPAL)
    monkeypatch.setattr(broker_release_retry, "owner_live", _live)
    await _snapshot(sqlite_db, "block")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/reviews"):
            return httpx.Response(200, json=[_review("VERDICT: BLOCK")])
        return github(request)

    await CiWatch(httpx.MockTransport(answer)).poke()
    card = await _card(sqlite_db)
    assert card.status == "open" and card.waiting_until is None
    assert await _messages(sqlite_db) == []
