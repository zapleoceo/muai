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
                [(29_000, None), (30_000, None), (30_001, None), (4_000, "breach_queue")],
            )
        ])
    summary = await marks.sla_summary()
    assert (summary["target_ms"], summary["decided"], summary["late"]) == (30_000, 4, 2)


@pytest.mark.asyncio
async def test_marks_and_waiting_count_use_live_receipt_with_owner_overrides(sqlite_db):
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    broker = "queue:agent.office@2/1"
    examples = (
        ("event", "401", "no_action", "needs_owner", "decided", "kv:receipt"),
        ("event", "402", None, "reply_needed", "deciding", None),
        ("event", "403", "expected", "needs_owner", "decided", "owner:dima"),
        ("event", "404", "security_alert", "spam", "decided", "kv:receipt"),
        ("event", "405", "no_action", "needs_owner", "closed", "kv:receipt"),
        ("transaction", "406", "to_finance", "needs_owner", "decided", "finance:import"),
    )
    async with sqlite_db() as session:
        for kind, ref, reaction, live, status, author in examples:
            session.add(InboxItemRow(
                source_kind=kind, source_ref=ref, received_at=now, status=status,
                reaction=reaction, decided_by=author,
                kv_receipt={"dispatcher_reaction": live, "dispatcher_by": broker},
            ))

    found = await marks.marks([401, 402, 403, 404, 405, 406])
    assert {number: row["reaction"] for number, row in found.items()} == {
        401: "needs_owner", 402: "reply_needed", 403: "expected",
        404: "security_alert", 405: "needs_owner",
    }
    assert found[401]["decided_by"] == found[402]["decided_by"] == broker
    assert found[403]["decided_by"] == "owner:dima"
    assert (await marks.sla_summary())["waiting"] == 3


@pytest.mark.asyncio
async def test_closed_card_ends_the_waiting(sqlite_db):
    """The owner closed the card, so the input must not ask for them again."""
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.intake_common import office_room
    from vera_shared.timeutil import utc_naive_now

    async with sqlite_db() as session:
        for ref, state in (("501", "done"), ("502", "cancelled"), ("503", "open"), ("504", None)):
            session.add(InboxItemRow(source_kind="event", source_ref=ref, received_at=utc_naive_now(),
                                     status="decided", reaction="reply_needed", decided_by="kv:receipt"))
            if state:
                session.add(RoomTaskRow(room=office_room(), task_id=f"vera-inbox-{ref}", status=state,
                                        created_by="office_dashboard"))

    found = await marks.marks([501, 502, 503, 504])
    assert {ref for ref, mark in found.items() if marks.waits_for_owner(mark)} == {503, 504}
    assert marks.matches_filters(found[504], "reply_needed", True)
    assert not marks.matches_filters(found[501], "reply_needed", True)
    assert (await marks.sla_summary())["waiting"] == 2
