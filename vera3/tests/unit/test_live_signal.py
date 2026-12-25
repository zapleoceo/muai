"""The program's own signal decides whether a session works, is free or is gone."""
from datetime import timedelta

import httpx
import pytest
from dashboard import pm_presence as watchdog
from dashboard.console import overview
from dashboard.console.live_topics import probe_all
from test_pm_presence import _held
from vera_mcp.server import build_app
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal, pm_models
from vera_shared.office import pm_presence as pulse
from vera_shared.office.absence import presence_of
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.session_forget import forget_silent
from vera_shared.timeutil import utc_naive_now

SEC, MIN = timedelta(seconds=1), timedelta(minutes=1)
ROOM_TOKEN, MEMORY_TOKEN = "room-token-0123456789-0123456789", "memory-token-0123456789-01234567"


def _mark(state, beat, **more):
    return {live_signal.KEY: {"state": state, "beat": beat.isoformat()}, **more}


def _state(info, seen, now, status="enrolling", **more):
    return pulse.presence(info, 1, status, seen, now, room="main", **more).state


def test_the_signal_beats_the_contact():
    now = utc_naive_now()
    hour_ago = now - 60 * MIN
    assert _state(_mark("working", now - 89 * SEC), hour_ago, now) == "working"
    assert _state(_mark("free", now), hour_ago, now, lease_until=now + MIN) == "free"
    assert _state(_mark("working", now - 90 * SEC), hour_ago, now) == "offline"
    assert _state(_mark("closed", now), now - SEC, now, lease_until=now + MIN) == "offline"
    # A call that came after the loss proves the session without its signal.
    assert _state(_mark("closed", now - MIN), now, now) == "free"
    assert _state(_mark("working", now - 5 * MIN), now - 4 * MIN, now, lease_until=now + MIN) == "offline"
    assert _state(_mark("working", now), now, now, status="disabled") == "offline"


def test_a_signal_lifts_the_silence_mark_of_the_watchdog():
    now = utc_naive_now()
    seen = now - 60 * MIN
    lost = {pulse.KEY: {"epoch": 1, "status": "offline", "reason": "timeout", "seen": seen.isoformat()}}
    assert _state(lost, seen, now, lease_until=now + MIN) == "offline"
    for state in ("free", "working"):
        assert _state(_mark(state, now, **lost), seen, now) == state
        assert not pulse.detached(_mark(state, now, **lost), 1, seen, now)
    assert _state(_mark("closed", now, **lost), seen, now) == "offline"


def test_without_a_signal_only_contact_counts():
    now = utc_naive_now()
    assert _state({}, now - 2 * MIN, now) == "free"
    assert _state({}, now - 3 * MIN, now) == "offline"
    assert _state({}, now - 14 * MIN, now, lease_until=now + MIN) == "free"  # given, not started
    assert _state({}, now - 14 * MIN, now, lease_until=now + MIN, work_until=now + MIN) == "working"
    assert _state({}, now - 15 * MIN, now, lease_until=now + MIN) == "offline"
    assert _state({}, now, now, status="offline") == "offline"
    waits = {"session": "S", pulse.LISTENER: {"session": "S", "epoch": 1, "room": "main", "at": now.isoformat()}}
    assert _state(waits, now, now) == "free"
    assert _state(waits, now, now, work_until=now + MIN) == "working"


def test_a_server_executor_is_known_by_its_own_pulse():
    now = utc_naive_now()
    assert _state({}, now - MIN, now, server=True) == "free"
    assert _state({}, now - MIN, now, server=True, work_until=now + MIN) == "working"
    assert _state({}, now - 3 * MIN, now, server=True, lease_until=now + MIN, work_until=now + MIN) == "offline"


@pytest.mark.parametrize("mark", [None, "x", {}, {"state": "working"}, {"state": "odd", "beat": "2026-12-25T00:00:00"},
                                  {"state": "free", "beat": "2026-12-25T00:00:00+00:00"}])
def test_a_broken_mark_is_no_signal(mark):
    assert live_signal.signal_of({live_signal.KEY: mark}) is None


def test_a_client_cannot_write_the_mark():
    from vera_shared.room.lease_instances import _clean_info

    assert _clean_info({live_signal.KEY: "x", "ok": "1"}) == {"ok": "1"}


@pytest.mark.asyncio
async def test_the_route_saves_the_state_and_moves_the_topic(sqlite_db, monkeypatch):
    monkeypatch.setenv("MCP_TOKENS", f"claude:{MEMORY_TOKEN}")
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_TOKEN}")
    ident = (await register_instance(principal="dot", session="Codex_Example"))["instance_id"]
    async with sqlite_db() as db:
        (await db.get(Instance, ident)).last_seen_at = utc_naive_now() - 60 * MIN
    transport = httpx.ASGITransport(app=build_app())

    async def send(sessions, token=ROOM_TOKEN):
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            return await c.post("/mcp/presence", json={"sessions": sessions},
                                headers={"Authorization": f"Bearer {token}"})

    async def shown():
        reg, = (await overview.overview()).registrations
        return reg.presence, (await probe_all())["presence"]

    silent, before = await shown()
    assert silent == "offline"
    answer = await send({ident: "working", "li_unknown": "free"})
    assert answer.status_code == 200 and answer.json() == {"known": [ident]}
    working, first = await shown()
    assert working == "working" and first != before
    await send({ident: "working"})
    assert (await shown())[1] == first  # a repeat does not wake the screens
    await send({ident: "closed"})
    assert await shown() == ("offline", before)
    assert (await send({ident: "asleep"})).status_code == 400
    assert (await send([ident])).status_code == 400
    assert (await send({ident: "free"}, MEMORY_TOKEN)).status_code == 403
    assert (await send({ident: "free"}, "wrong")).status_code == 401


@pytest.mark.asyncio
async def test_a_closed_session_gets_no_new_work(sqlite_db):
    ident = (await register_instance(principal="codex", session="S",
                                     client_info={"executor_model": "gpt-6.1-terra"}))["instance_id"]
    async with sqlite_db() as db:
        assert ident in await pm_models.profiles(db, utc_naive_now())
    await live_signal.record({ident: "closed"})
    async with sqlite_db() as db:
        assert ident not in await pm_models.profiles(db, utc_naive_now())


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "asked"), [("working", 0), ("free", 1)])
async def test_long_work_without_office_calls_is_not_silence(sqlite_db, state, asked):
    ident, now = await _held(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(Instance, ident)
        row.client_info = {**row.client_info, **_mark(state, now + 16 * MIN)}
    assert await watchdog.check_presence(now + 16 * MIN) == asked


@pytest.mark.asyncio
async def test_a_signalling_session_is_neither_forgotten_nor_absent(sqlite_db):
    now = utc_naive_now()
    ident = (await register_instance(principal="codex", session="S"))["instance_id"]
    async with sqlite_db() as db:
        (await db.get(Instance, ident)).last_seen_at = now - timedelta(days=3)
    async with sqlite_db() as db:
        assert await presence_of(db, ["S"], now) == {"S": False}
    await live_signal.record({ident: "working"})
    assert await forget_silent() == {}
    async with sqlite_db() as db:
        assert await presence_of(db, ["S"], utc_naive_now()) == {"S": True}
        row = await db.get(Instance, ident)
        row.client_info = {**row.client_info, **_mark("working", now - timedelta(days=3))}
    assert (await forget_silent())["sessions"] == 1


@pytest.mark.asyncio
async def test_a_server_executor_follows_its_registry_row(sqlite_db):
    ident = (await register_instance(principal="broker-claude", session="broker"))["instance_id"]
    async with sqlite_db() as db:
        db.add(Reg(executor_id=ident, principal="broker-claude", epoch=1, status="ready", runtime="aibroker-claude",
                   machine="server", last_seen_at=utc_naive_now(), ready_until=utc_naive_now() + MIN))
    assert (await overview.overview()).registrations[0].presence == "free"
    async with sqlite_db() as db:
        (await db.get(Reg, ident)).status = "offline"
    assert (await overview.overview()).registrations[0].presence == "offline"
