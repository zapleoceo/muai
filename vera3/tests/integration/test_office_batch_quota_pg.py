"""The quota of a batch on PostgreSQL: it is read under the lock of the file barrier and takes no lock of its own."""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from test_office_batch_delivery_pg import _ask, _cards, _tokens  # noqa: E402
from test_office_batches_pg import _rule_on, _setup, _start_together  # noqa: E402
from test_room_pg import pg_db, pytestmark  # noqa: E402, F401


async def _ready(db, monkeypatch, cards, sessions, used):
    """Sessions of one subscription."""
    from vera_shared.office import batch_delivery, batch_quota
    from vera_shared.office.registry import passport

    _rule_on(monkeypatch)
    monkeypatch.setattr(batch_delivery, "cards_left", batch_quota.cards_left)
    who, now = await _setup(db, cards, sessions), datetime.now(UTC)
    limits = [{"window": name, "percent_used": used, "resets_at": (now + timedelta(hours=2)).isoformat(),
               "measured_at": now.isoformat()} for name in ("5h", "week")]
    for handle in who:
        await passport.office_report("dot", handle, passport.UsageReport(passport.Profile(
            account_label="one@example.invalid", account_provider="anthropic"), limits, "get_usage"), room_only=True)
    return who


async def test_a_batch_is_given_while_somebody_holds_the_quota_lock(pg_db, monkeypatch):  # noqa: F811
    """The admission of the broker holds its lock and then waits for the file barrier. The reverse would be a deadlock."""
    from sqlalchemy import text
    from vera_shared.office import batch_delivery, batch_quota, file_barrier
    from vera_shared.office.executors.broker_reservations import one_at_a_time

    (one,) = await _ready(pg_db, monkeypatch, _cards("a", 4), 1, 50)
    seen = []

    async def _look(s, *args):
        left = await batch_quota.cards_left(s, *args)
        seen.append(list(await s.execute(text(
            "SELECT (classid::bigint << 32) + objid::bigint FROM pg_locks "
            "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"))))
        return left

    monkeypatch.setattr(batch_delivery, "cards_left", _look)
    async with one_at_a_time():
        assert len(_tokens(await asyncio.wait_for(_ask(one), 20))) == 4
    assert seen == [[(file_barrier.LOCK_KEY,)]]


@pytest.mark.parametrize("attempt", range(4))
async def test_two_sessions_at_once_do_not_spend_the_reserve_twice(pg_db, monkeypatch, attempt):  # noqa: F811
    """50% is spent, so four cards are left. The second session sees the leases of the first and gets one card."""
    who = await _ready(pg_db, monkeypatch, [*_cards("a", 3, priority=1), *_cards("b", 3)], 2, 50)
    _start_together(monkeypatch, 2)
    got = await asyncio.wait_for(asyncio.gather(*map(_ask, who)), 30)
    assert sorted(len(_tokens(result)) for result in got) == [1, 3]
    assert {result["batch"].get("limited") for result in got} == {None, "reserve"}


async def test_a_database_error_in_the_look_leaves_one_card(pg_db, monkeypatch):  # noqa: F811
    from sqlalchemy import text
    from vera_shared.office import batch_quota

    async def _broken(s, *_args):
        await s.execute(text("SELECT 1 / 0"))

    (one,) = await _ready(pg_db, monkeypatch, _cards("a", 3), 1, 0)
    monkeypatch.setattr(batch_quota, "_own_report", _broken)
    result = await _ask(one)
    assert len(_tokens(result)) == 1 and result["batch"]["limited"] == "unknown"
