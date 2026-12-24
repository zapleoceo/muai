"""A verified long poll can establish presence without sending Room messages."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import selection
from sqlalchemy import func, select
from test_room_passport_poll import ctx
from vera_mcp import room_tools
from vera_mcp.office_passport_types import ModelClaim
from vera_mcp.room_enrollment import room_rules_ack
from vera_mcp.room_inbox_wait import room_inbox_wait
from vera_mcp.room_instance_tools import room_executor_register
from vera_mcp.room_passport import room_executor_report
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.pm_presence import LISTENER, listening_at
from vera_shared.room import passport_poll as poll
from vera_shared.room.lease_instances import _clean_info
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SESSION = "Acer_Vera"
MODEL = "gpt-6.3-astra"


async def _register(monkeypatch, *, acknowledge=True, session=SESSION):
    monkeypatch.setenv("ROOM_NAMES", "main,other")
    monkeypatch.setenv("OFFICE_ROOM", "main")
    reply = await room_executor_register(ctx(), model=MODEL, session=session)
    handle, rules = reply["instance"], reply["rules"]
    if acknowledge:
        ack = await room_rules_ack(ctx(), handle, rules["version"], rules["sha256"])
        assert ack["ok"]
        report = await room_executor_report(ctx(), handle, model=ModelClaim(declared=MODEL))
        assert report["passport_receipt"]["recorded"]
    return handle


async def _check(sqlite_db, now, *, listening):
    active, _ = await selection.presence(now)
    assert active == ({SESSION.casefold(): "dot"} if listening else {})
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, now, "Vera", "Assess signal")
        assert list(routes) == ([SESSION] if listening else [])
        if listening:
            assert (routes[SESSION].principal, routes[SESSION].model) == ("dot", MODEL)
        assert await db.scalar(select(func.count()).select_from(RoomMessageRow)) == 0


async def test_silent_listener_presence_expires(sqlite_db, monkeypatch):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await _check(sqlite_db, utc_naive_now(), listening=False)
        now = utc_naive_now()
        monkeypatch.setattr(poll, "utc_naive_now", lambda: now)
        reply = await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=1)
        assert reply["timed_out"] and not reply["messages"]
        await _check(sqlite_db, now + timedelta(seconds=2), listening=True)
        await _check(sqlite_db, now + timedelta(seconds=179), listening=True)
        await _check(sqlite_db, now + timedelta(seconds=180), listening=False)


async def test_declared_poll_cycle_keeps_the_listener_until_its_next_return(sqlite_db, monkeypatch):
    """A session that walks its work once per 10 minutes stays a listener between its polls."""
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        now = utc_naive_now()
        monkeypatch.setattr(poll, "utc_naive_now", lambda: now)
        await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=1, poll_interval_s=600)
        await _check(sqlite_db, now + timedelta(seconds=600 + 179), listening=True)
        await _check(sqlite_db, now + timedelta(seconds=600 + 180), listening=False)


async def test_answer_with_messages_is_recorded_at_once(sqlite_db, monkeypatch):
    """Otherwise a listener that starts a turn right after the request looks like one that never read it."""
    monkeypatch.setattr(room_tools.room_push, "schedule_push", lambda _message: None)
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        now = utc_naive_now()
        for delay, body in ((0, None), (5, None), (10, "work")):
            monkeypatch.setattr(poll, "utc_naive_now", lambda delay=delay: now + timedelta(seconds=delay))
            if body:
                await room_tools.room_post(body, ctx("claude"), to="dot")
            reply = await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=1)
            assert bool(reply["messages"]) == bool(body)
            async with sqlite_db() as db:
                info = await db.scalar(select(Instance.client_info))
            assert info[LISTENER]["at"] == (now + timedelta(seconds=delay if body else 0)).isoformat()


async def test_silent_listener_routes_ordinary_task(sqlite_db, monkeypatch):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await room_inbox_wait(ctx(), instance=handle, session=SESSION, to="dot", timeout_s=1)
        target, principal, _ = await selection.select_executor("Vera", "tech", "Check")
        assert (target, principal) == (SESSION, "dot")
        other, _, _ = await selection.select_executor("Vera", "tech", "Check", exclude=[SESSION])
        assert other != SESSION


@pytest.mark.parametrize(("session", "listed"), [("DOT", {"dot": "dot"}), ("pm_astra_cloud", {})])
async def test_special_route_needs_a_matching_account(sqlite_db, monkeypatch, session, listed):
    with writing_as(AGENT):
        handle = await _register(monkeypatch, session=session)
        await room_inbox_wait(ctx(), instance=handle, session=session, to="dot", timeout_s=1)
        active, _ = await selection.presence(utc_naive_now())
        assert active == listed


async def test_listener_does_not_survive_new_epoch_or_forged_metadata():
    now = utc_naive_now()
    mark = {"epoch": 1, "session": SESSION, "room": "main", "at": now.isoformat()}
    info = {"session": SESSION, LISTENER: mark}
    assert LISTENER not in _clean_info(info)
    assert listening_at(info, 2, "main", now) is None
    assert listening_at(info, 1, "main", now - timedelta(seconds=1)) is None
    assert listening_at({**info, "session": "changed"}, 1, "main", now) is None
    assert listening_at({**info, LISTENER: {}}, 1, "main", now) is None
    assert listening_at({**info, LISTENER: {**mark, "at": "bad"}}, 1, "main", now) is None


async def test_unacknowledged_listener_still_counts(sqlite_db, monkeypatch):
    with writing_as(AGENT):
        handle = await _register(monkeypatch, acknowledge=False)
        reply = await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=1)
        assert reply["rules_outdated"] and not reply["messages"]
        assert "required" not in reply
        await _check(sqlite_db, utc_naive_now(), listening=True)


@pytest.mark.parametrize("filters", [
    {"room": "other", "session": SESSION},
    {"session": "Acer_Panel"},
    {"session": SESSION, "to": "claude"},
])
async def test_unrelated_poll_does_not_enable_dispatch(sqlite_db, monkeypatch, filters):
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        reply = await room_inbox_wait(ctx(), instance=handle, timeout_s=1, **filters)
        assert reply["timed_out"] and not reply["messages"]
        await _check(sqlite_db, utc_naive_now(), listening=False)
