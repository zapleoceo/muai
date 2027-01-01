"""The contract of test_read_contract.py for office_wait and office_accept, through the registered tools.

Offers stay opaque; personal metadata does not block acceptance or replay of a live lease."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import read_contract_world as world
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_room_inbox_event import ctx
from vera_mcp import server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_e4_synthetic import (  # noqa: E402
    open_task,
    ready_executor,
    router,
    set_policy,
)
from vera_shared.db import (  # noqa: F401, E402 — таблицы для sqlite_db
    models_console,
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.db.models_office_offers import OfficeOfferRow  # noqa: E402
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow  # noqa: E402
from vera_shared.office.dispatch import live  # noqa: E402
from vera_shared.room import privacy  # noqa: E402
from vera_shared.room.lease_check import StaleInstance  # noqa: E402
from vera_shared.room.lease_instances import register_instance  # noqa: E402

pytestmark = pytest.mark.asyncio

CARD = "offer-card"
STALE = ("stale_instance", "instance handle is stale")
OPAQUE = {"offer_id", "offer_epoch", "expires_at"}


@pytest.fixture(autouse=True)
def _canary(monkeypatch):
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    # An offer lives until the next round. On a slow machine 5 s are over before the last check of a test.
    monkeypatch.setattr("vera_shared.office.dispatch.schedule.ROUND_OFFSETS_S", (0, 600, 1200, 1800))
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", "claude,claude-duet")
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary,claude-duet:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")


async def _executor(principal: str, session: str) -> str:
    return await ready_executor(principal, session=session, label=session,
                                client_info={"executor_model": "claude-sonnet-5"})


async def _setup(db, principal: str = "claude", session: str = "Fresh") -> str:
    handle = await _executor(principal, session)
    await set_policy(db, ["claude", "claude-duet"])
    await open_task(db, CARD)
    return handle


async def _call(name: str, principal: str, **arguments) -> tuple[bool, object]:
    tool = server.build_room_mcp()._tool_manager._tools[name]
    try:
        return True, await tool.fn(ctx=ctx(principal), **arguments)
    except (ToolError, StaleInstance) as refusal:  # the admission check raises its own error
        return False, str(refusal)


async def _offers(principal: str, handle: str) -> list[dict]:
    ok, reply = await _call("office_wait", principal, instance=handle)
    assert ok and reply["status"] == "ready", reply
    text = str(reply)
    assert CARD not in text and world.SECRET not in text, text
    assert all(set(offer) == OPAQUE for offer in reply["offers"]), reply
    return reply["offers"]


async def _accept(principal: str, handle: str, offer: dict) -> tuple[bool, object]:
    return await _call("office_accept", principal, instance=handle, offer_id=offer["offer_id"],
                       offer_epoch=offer["offer_epoch"])


async def _mark_personal(db) -> None:
    async with db() as s:
        (await s.get(RoomTaskRow, ("main", CARD))).title = world.SECRET
    await privacy.mark_card(room="main", task_id=CARD, personal=True, agent="owner")


async def _no_lease(db) -> None:
    async with db() as s:
        card = await s.get(RoomTaskRow, ("main", CARD))
        claimed = await s.scalar(select(RoomTaskEventRow.id).where(RoomTaskEventRow.kind == "claimed"))
        accepted = await s.scalar(select(OfficeOfferRow.offer_id).where(OfficeOfferRow.state == "accepted"))
    assert (card.lease_holder, card.fencing_token, claimed, accepted) == (None, 0, None, None)


def _clean_refusal(ok: bool, text: object, code: str | tuple[str, ...]) -> None:
    assert not ok and str(text).startswith(code), text
    assert CARD not in str(text) and world.SECRET not in str(text), text


async def test_an_ordinary_card_is_offered_and_accepted(sqlite_db):
    handle = await _setup(sqlite_db)
    assert await live.offer_due(router(), "main", CARD) == 1
    (offer,) = await _offers("claude", handle)
    ok, first = await _accept("claude", handle, offer)
    assert ok and (first["task_id"], first["fencing_token"]) == (CARD, 1), first
    ok, again = await _accept("claude", handle, offer)  # the answer was lost on the way
    assert ok and again == first, again


async def test_a_card_marked_before_the_offer_goes_only_to_those_who_read_it(sqlite_db):
    foreign = await _setup(sqlite_db)
    await _mark_personal(sqlite_db)
    assert await live.offer_due(router(), "main", CARD) == 0
    assert await _offers("claude", foreign) == []
    duet = await _executor("claude-duet", "Duet")
    assert await live.offer_due(router(), "main", CARD) == 1
    assert await _offers("claude", foreign) == []
    (offer,) = await _offers("claude-duet", duet)
    _clean_refusal(*await _accept("claude", foreign, offer), "offer_lost")
    await _no_lease(sqlite_db)
    ok, first = await _accept("claude-duet", duet, offer)
    assert ok and first["task_id"] == CARD, first
    ok, again = await _accept("claude-duet", duet, offer)
    assert ok and again == first, again


async def test_a_card_marked_after_the_offer_can_still_be_accepted(sqlite_db):
    handle = await _setup(sqlite_db)
    assert await live.offer_due(router(), "main", CARD) == 1
    await _mark_personal(sqlite_db)
    (offer,) = await _offers("claude", handle)
    ok, first = await _accept("claude", handle, offer)
    assert ok and first["task_id"] == CARD and first["title"] == world.SECRET, first
    async with sqlite_db() as db:
        card = await db.get(RoomTaskRow, ("main", CARD))
        assert card.personal is True and card.lease_holder == "claude"
        assert card.fencing_token == first["fencing_token"] == 1


async def test_a_repeated_accept_keeps_the_lease_when_the_mark_changes(sqlite_db):
    handle = await _setup(sqlite_db)
    assert await live.offer_due(router(), "main", CARD) == 1
    (offer,) = await _offers("claude", handle)
    ok, first = await _accept("claude", handle, offer)
    assert ok, first
    await _mark_personal(sqlite_db)
    ok, again = await _accept("claude", handle, offer)
    assert ok and again == {**first, "title": world.SECRET}, again


async def test_a_revoked_or_foreign_instance_accepts_nothing(sqlite_db):
    handle = await _setup(sqlite_db)
    assert await live.offer_due(router(), "main", CARD) == 1
    (offer,) = await _offers("claude", handle)
    neighbour = await _executor("claude", "Second")  # the same account, not the addressee
    _clean_refusal(*await _accept("claude", neighbour, offer), "offer_lost")
    stranger = await _executor("claude-duet", "Duet")
    _clean_refusal(*await _accept("claude", stranger, offer), STALE)
    _clean_refusal(*await _accept("claude-duet", handle, offer), STALE)
    # A new registration of the same session revokes the handle the offer was made to.
    renewed = (await register_instance(principal="claude", resume=handle))["instance"]
    _clean_refusal(*await _accept("claude", handle, offer), STALE)
    ok, reply = await _call("office_wait", "claude", instance=handle)
    _clean_refusal(ok, reply, STALE)
    _clean_refusal(*await _accept("claude", renewed, offer), "not_allowed")  # not ready again yet
    await _no_lease(sqlite_db)
