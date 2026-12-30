"""Per-pass totals and isolated recovery for the Office PM."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_supervision as pm
from dashboard import pm_sweep
from sqlalchemy.ext.asyncio import AsyncSession
from supervision_kit import NOW, ago, card, event, store
from vera_shared.room.attention import Attention

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setattr(pm, "_rounds", {})
    monkeypatch.setattr(pm.pm_waiting, "_quiet", {})
    monkeypatch.setattr(pm, "free_ready_cards", AsyncMock())


async def test_auxiliary_timeout_and_cancellation(caplog):
    async def wait():
        await asyncio.Event().wait()

    assert not await pm_sweep.optional("startup", wait, timeout_s=0)
    assert "TimeoutError" in caplog.text
    assert await pm_sweep.optional("retry", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await pm_sweep.optional("retry", AsyncMock(side_effect=asyncio.CancelledError()))


async def test_interrupted_stages_do_not_repeat_the_slow_prefix():
    async def stalled():
        for key in pm_sweep.rotate("slow", ["first", "tail"]):
            assert key == "first"
            await asyncio.Event().wait()

    assert not await pm_sweep.optional("slow", stalled, timeout_s=0)
    assert list(pm_sweep.rotate("other", ["first", "tail"])) == ["first", "tail"]
    assert list(pm_sweep.rotate("slow", ["first", "tail", "new"])) == ["tail", "new", "first"]
    assert "slow" not in pm_sweep._cursor


async def test_every_live_card_counted_even_when_recovery_fails(sqlite_db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=pm_sweep.__name__)
    pm.free_ready_cards.side_effect = RuntimeError("private failure details")
    await store([card("private-closed", status="done"), card("private-ended", status="cancelled"),
                 card("private-hold", recovery_hold=True),
                 card("private-own", status="open", project="muai"),
                 card("private-fresh", status="open", updated_at=NOW),
                 *[card(f"private-{i}", status="blocked") for i in range(60)]])
    monkeypatch.setattr(pm, "_signal", AsyncMock(return_value=True))
    assert len(await pm.reconcile_office(NOW)) == 60
    messages = " ".join(r.getMessage() for r in caplog.records if r.name == pm_sweep.__name__)
    assert "free_ready_cards (RuntimeError)" in messages
    assert "total=63 early=1 excluded=1 scheduled=1 due=60 attempted=60 deferred=0" in messages
    assert "private" not in messages


async def test_busy_row_keeps_no_backoff_and_tail_runs(sqlite_db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=pm_sweep.__name__)
    await store([card("a", status="blocked"), card("b", status="blocked")])
    original = AsyncSession.get
    attempted = []

    async def busy(db, model, identity, **kwargs):
        if model is pm.Task and kwargs.get("with_for_update"):
            assert kwargs["with_for_update"] == {"skip_locked": True}
            attempted.append(identity[1])
            if identity[1] == "a":
                return None
        return await original(db, model, identity, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", busy)
    rest = []
    monkeypatch.setattr(pm.pm_waiting, "rest", lambda _, key, *_args: rest.append(key))
    await pm.reconcile_office(NOW)
    assert attempted == ["a", "b"] and "a" not in rest
    assert "busy_or_gone=1" in caplog.text
    await pm.reconcile_office(NOW)
    assert attempted.count("a") == 2


async def test_cancelled_attempt_rotates_without_losing_tail(sqlite_db, monkeypatch):
    await store([card("a", status="blocked"), card("b", status="blocked")])
    monkeypatch.setattr(pm, "_signal", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await pm.reconcile_office(NOW)
    assert list(pm._rounds["main"]) == ["b", "a"]


async def test_handoff_uses_offer_age_and_keeps_holder(sqlite_db):
    await store([card("handoff", project="muai", pending_handoff_to="codex", last_progress_at=ago(90)),
                 event("handoff", "handoff_offer", 1, {"action": "offer", "to": "codex"})])
    assert await pm.reconcile_office(NOW) == []
    assert await pm.reconcile_office(NOW + timedelta(minutes=3)) == ["handoff"]
    assert await pm.reconcile_office(NOW + timedelta(minutes=4)) == []
    async with sqlite_db() as db:
        row = await db.get(pm.Task, ("main", "handoff"))
        assert (row.lease_holder, row.fencing_token, row.pending_handoff_to) == ("claude", 1, "codex")
        assert not row.responsible and not row.next_action and not row.next_checkpoint_at


async def test_protected_handoffs_stay_silent():
    label = Attention("handoff_pending", "", None, None, None)
    for fields in ({"personal": True}, {"waiting_decision_owner": "owner"}, {"waiting_until": ago(10)}):
        row = card("held", project="muai", pending_handoff_to="codex", **fields)
        assert not pm.pm_completion.supervise(row, label, {})
    row = card("held", project="muai", pending_handoff_to="codex", next_checkpoint_at=ago(-10))
    assert not pm.pm_completion.supervise(row, label, {"stage_at": ago(10)})
    assert pm._due(row, label, {}, NOW) is None


async def test_quiet_live_card_does_not_consume_the_blocked_card_budget(sqlite_db, monkeypatch):
    monkeypatch.setattr(pm, "_CHECK_LIMIT", 1)
    await store([
        card("quiet", next_checkpoint_at=ago(60), last_progress_at=ago(90)),
        event("quiet", "progress", 90),
        card("blocked", status="blocked", next_checkpoint_at=ago(5)), event("blocked", "blocked", 5),
    ])
    assert await pm.reconcile_office(NOW) == ["blocked"]
    async with sqlite_db() as db:
        quiet = await db.get(pm.Task, ("main", "quiet"))
        assert quiet.status == "in_progress" and quiet.lease_holder == "claude"
        assert quiet.lease_until == NOW + timedelta(hours=9)
