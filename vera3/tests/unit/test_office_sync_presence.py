"""Visibility follows reports. Eligibility remains tied to live receipts."""
from datetime import timedelta

import pytest
from dashboard import pm_presence as watchdog
from dashboard.console import overview
from dashboard.console.agents_screen import agents_screen
from test_pm_presence import SESSION, TERRA, _held
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_presence as pulse
from vera_shared.room import passport_poll
from vera_shared.room.lease_instances import RegistrationConflict, register_instance
from vera_shared.timeutil import utc_naive_now

MIN = timedelta(minutes=1)
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("busy", [False, True])
async def test_no_early_pm_warning_or_duplicate(sqlite_db, busy):
    if busy:
        ident, now = await _held(sqlite_db, seconds=3600)
    else:
        card = await register_instance(principal="codex", session=SESSION, label=SESSION,
                                       client_info={"executor_model": TERRA})
        ident, now = card["instance_id"], utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(Instance, ident)
        row.last_seen_at = now - 20 * MIN
        row.label = SESSION
        passport_poll.schedule(row, row.last_seen_at, reported=True)
        db.add(Reg(executor_id=ident, principal="codex", epoch=row.epoch,
                   status="busy" if busy else "enrolling", runtime="Room MCP", machine="test",
                   last_seen_at=row.last_seen_at, model={"declared": TERRA}))
    reg, = (await overview.overview()).registrations
    assert reg.alive and reg.next_sync_at == now + 10 * MIN
    screen = await agents_screen()
    session, = (s for group in screen.accounts for s in group.sessions)
    assert session.alive and session.active_until == reg.presence_until == now + 12 * MIN
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="codex", label=SESSION, session="duplicate")
    assert await watchdog.check_presence(now + 11 * MIN) == 0
    assert await watchdog.check_presence(now + 12 * MIN) == 1
    assert await watchdog.check_presence(now + 13 * MIN) == 0


async def test_schedule_is_epoch_bound_and_does_not_refresh_listener():
    seen = utc_naive_now()
    row = Instance(epoch=1, client_info={"session": SESSION})
    passport_poll.schedule(row, seen)
    assert pulse.sync_due(row.client_info, 1, seen) is None
    passport_poll.schedule(row, seen, reported=True)
    due = pulse.sync_due(row.client_info, 1, seen)
    assert due == seen + 30 * MIN
    assert pulse.sync_due(row.client_info, 2, seen) is None
    assert pulse.active_until("busy", seen, due, next_sync=due) == due + 2 * MIN
    assert pulse.active_until("busy", seen, due + 2 * MIN, next_sync=due) is None
    for status in ("disabled", "sleeping", "offline", "reconnect", "archived"):
        assert pulse.active_until(status, seen, seen, next_sync=due) is None
    info = {**row.client_info, pulse.LISTENER: {"session": SESSION, "epoch": 1,
                                               "room": "main", "at": seen.isoformat()}}
    assert pulse.listening_at(info, 1, "main", seen + 4 * MIN) is None
    passport_poll.schedule(row, due)
    assert pulse.sync_due(row.client_info, 1, seen) == due
    passport_poll.schedule(row, due, reported=True)
    assert pulse.sync_due(row.client_info, 1, due) == due + 30 * MIN
