import pytest
from dashboard.console.inbox import marks


def test_waits_for_owner_only_for_open_owner_reactions():
    assert marks.waits_for_owner({"reaction": "needs_owner", "status": "decided"})
    assert marks.waits_for_owner({"reaction": "security_alert", "status": "new"})
    assert not marks.waits_for_owner({"reaction": "needs_owner", "status": "closed"})
    assert not marks.waits_for_owner({"reaction": "spam", "status": "decided"})
    assert not marks.waits_for_owner(None)


def test_reactions_match_contract():
    from vera_shared.inbox.contracts import REACTIONS
    assert marks.REACTIONS == REACTIONS



@pytest.mark.asyncio
async def test_summary_uses_dispatcher_deadline(sqlite_db):
    from server_dispatcher.trace import sla_state
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    async with sqlite_db() as session:
        session.add_all([
            InboxItemRow(
                source_kind="event", source_ref=str(index), decided_at=now,
                decision_ms=elapsed, sla_state=sla_state(elapsed, breach),
            )
            for index, (elapsed, breach) in enumerate(
                [(59_000, None), (60_000, None), (60_001, None), (4_000, "breach_queue")],
            )
        ])
    summary = await marks.sla_summary()
    assert (summary["target_ms"], summary["decided"], summary["late"]) == (60_000, 4, 2)
