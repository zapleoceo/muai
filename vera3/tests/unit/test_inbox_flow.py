"""The flow report names the stage that lost time and never shows the content."""
import re
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import flow, marks, stuck, stuck_signal
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add, event
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxAttemptRow, InboxItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import jobs
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

FACTS = {"ms": 60_000, "receipt": {}, "job": {}, "media": False, "failed": False, "asked": False}


@pytest.mark.parametrize("facts,cause", [
    ({"ms": None, "job": {"second_pass": "x"}}, "undecided"),
    ({"job": {"second_pass": "x", "clarification": True}}, "second_pass"),
    ({"job": {"clarification": True}}, "owner_answer"),
    ({"receipt": {"clarification": True}}, "owner_answer"),
    ({"receipt": {"reaction": "ci"}, "job": {"rechecks": 1}}, "ci_check"),
    ({"receipt": {"ci_key": "k"}}, "ci_check"),
    ({"media": True, "job": {"rechecks": 1}}, "media"),
    ({"failed": True, "asked": True}, "model_error"),
    ({"job": {"rechecks": 1}, "asked": True}, "recheck"),
    ({"asked": True}, "model_slow"),
    ({"receipt": None, "job": None}, "other"),
])
def test_late_cause(facts, cause):
    assert flow.late_cause({**FACTS, **facts}) == cause


def test_first_clock_survives_only_a_look_after_the_decision():
    previous = {"decision_ms": 900, "late": False, "at": "old"}
    kept = {"decision_ms": 900, "late": False}
    assert jobs.first_clock({"clarification": True}, previous) == kept
    assert jobs.first_clock({"second_pass": "x"}, previous) == kept
    assert jobs.first_clock({"rechecks": 1}, previous) == {}
    assert jobs.first_clock({"clarification": True}, None) == {}


@pytest.mark.asyncio
async def test_pending_receipt_is_not_a_decision(sqlite_db):
    now = utc_naive_now()
    old = now - timedelta(minutes=5)
    receipts = ({"decision": "pending"}, {"decision": "pending", "clarification": True}, {"decision": "memory"}, None)
    async with sqlite_db() as s:
        s.add_all([InboxItemRow(source_kind="event", source_ref=str(n), received_at=old, status="deciding",
                                decision_ms=900, sla_state="in_time", kv_receipt=receipt)
                   for n, receipt in enumerate(receipts, 1)])
        s.add(InboxItemRow(source_kind="event", source_ref="9", received_at=now, status="deciding",
                           decision_ms=900, sla_state="in_time", kv_receipt={"decision": "pending"}))
    async with sqlite_db() as s:
        (await s.get(InboxItemRow, 1)).decided_at = now
    async with sqlite_db() as s:
        samples = await marks.decision_samples(s, now - timedelta(days=1), now)
    assert [(ms, ok) for _, ms, ok in samples] == [(None, False), (900, True), (900, True), (900, True)]


@pytest.mark.asyncio
async def test_report_groups_sources_without_content(sqlite_db, monkeypatch):
    now = utc_naive_now()
    async with sqlite_db() as s:
        s.add_all([
            EventRow(id=1, source="telegram", source_event_id="1", content_text="private", occurred_at=now,
                     metadata_={"media_kind": "photo", "media_recognition": "ok_broker"}, triage_status="done"),
            EventRow(id=4, source="telegram", source_event_id="4", content_text="private", occurred_at=now,
                     metadata_={"media_kind": "video"}, triage_status="done"),
            InboxItemRow(id=4, source_kind="event", source_ref="4", source="telegram", received_at=now, status="decided",
                         decision_ms=70_000, sla_state="late", kv_receipt={"decision": "memory"}, kv_job={"rechecks": 1}),
            InboxItemRow(id=1, source_kind="event", source_ref="1", source="telegram", received_at=now, status="decided",
                         decision_ms=90_000, sla_state="late", kv_receipt={"decision": "memory", "reason": "private"}),
            InboxItemRow(id=2, source_kind="event", source_ref="2", source="gmail", received_at=now, status="decided",
                         decision_ms=2_000, sla_state="in_time", kv_receipt={"decision": "memory"}),
            InboxItemRow(id=3, source_kind="event", source_ref="3", source="gmail", received_at=now, status="decided",
                         decision_ms=70_000, sla_state="late", kv_receipt={"decision": "memory"}),
            InboxAttemptRow(item_id=3, n=1, outcome="error", at=now),
            InboxAttemptRow(item_id=3, n=2, outcome="ok", at=now + timedelta(minutes=1)),
            # The first model of the chain ran out of time and the second one answered in the same pass.
            InboxItemRow(id=5, source_kind="event", source_ref="5", source="slack", received_at=now, status="decided",
                         decision_ms=80_000, sla_state="late", kv_receipt={"decision": "memory"}, kv_job={"rechecks": 1}),
            InboxAttemptRow(item_id=5, n=1, outcome="timeout", at=now),
            InboxAttemptRow(item_id=5, n=2, outcome="ok", at=now)])
    monkeypatch.setattr(stuck, "find_stuck", AsyncMock(return_value=[{"id": 7, "stage": "no_job", "age_s": 90}]))
    report = await flow.flow_report(24)
    assert (report["total"], report["within"], report["share_pct"]) == (5, 1, 20.0)
    assert report["sources"]["telegram"]["late"] == {"media": 1, "recheck": 1}
    assert report["sources"]["gmail"]["late"] == {"model_error": 1}
    assert report["sources"]["slack"]["late"] == {"recheck": 1}
    assert (report["stuck"]["count"], report["stuck"]["stages"]) == (1, {"no_job": 1})
    assert "private" not in str(report)


NOW = utc_naive_now()
PENDING = {"decision": "pending"}


def _at(**delta):
    return jobs.stamp(NOW + timedelta(**delta))


@pytest.mark.parametrize("age,receipt,job,status,stage", [
    (30, None, None, "done", None),
    (90, None, None, "done", "no_job"),
    (900, None, {"state": "excluded"}, "done", None),
    (900, None, {"state": "queued", "due": _at(minutes=-6)}, "done", "no_attempt"),
    (900, None, {"state": "queued", "due": _at(minutes=-1)}, "done", None),
    (900, {"decision": "memory"}, {"state": "decided"}, "done", None),
    (900, {"decision": "memory", "answer_unresolved": True}, {"state": "decided"}, "done", "answer_unresolved"),
    (900, PENDING, {"state": "specialist", "due": _at(minutes=3)}, "done", None),
    (900, PENDING, {"state": "specialist"}, "done", "no_attempt"),
    (900, PENDING, None, "done", "no_attempt"),
    (900, PENDING, {"state": "fallback", "manual_review": True, "due": _at(minutes=9)}, "done", None),
    (900, None, {"state": "fallback", "manual_review": True, "due": _at(minutes=9)}, "processing", None),
    (900, PENDING, {"state": "failed", "manual_review": True}, "done", "failed"),
    (900, PENDING, {"state": "failed"}, "media_pending", "failed"),
    (900, PENDING, {"state": "specialist", "manual_review": True, "due": _at(minutes=3)}, "media_pending", None),
    (4000, PENDING, {"state": "specialist", "due": _at(minutes=3)}, "media_pending", "media_stalled"),
])
def test_stuck_stage(age, receipt, job, status, stage):
    row = {"received_at": NOW - timedelta(seconds=age), "receipt": receipt, "status": status}
    assert stuck.stuck_stage(row, job, NOW) == stage


@pytest.mark.asyncio
async def test_find_stuck_skips_fresh_hidden_and_old_inputs(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, event(1, received_at=now - timedelta(minutes=10)), event(2, received_at=now),
              event(3, received_at=now - timedelta(minutes=10), status="hidden"),
              event(4, received_at=now - timedelta(days=3), at=now - timedelta(days=3)))
    found = await stuck.find_stuck(timedelta(days=2))
    assert [(item["id"], item["stage"]) for item in found] == [(1, "no_job")]
    assert "private" not in str(found)


@pytest.mark.asyncio
async def test_new_numbers_reach_dot_and_duet_once(sqlite_db):
    now = utc_naive_now()
    items = [{"id": 7, "stage": "no_job", "age_s": 90}]
    key = await stuck_signal.signal(items, now)
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), key))
    assert card.project == "personal" and card.auto_pickup and "№7" in card.next_action
    more = [*items, {"id": 9, "stage": "no_attempt", "age_s": 400}]
    assert await stuck_signal.signal(items, now + timedelta(hours=1)) is None
    assert await stuck_signal.signal(more, now + timedelta(minutes=1)) is None
    again = await stuck_signal.signal(more, now + stuck_signal.GAP + timedelta(seconds=1))
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), again))
    assert "№9" in card.next_action and "№7" not in card.next_action


@pytest.mark.asyncio
async def test_every_number_is_named_in_some_card(sqlite_db):
    now = utc_naive_now()
    items = [{"id": 1000 + n, "stage": "no_job", "age_s": 90} for n in range(205)]
    named: list[str] = []
    while key := await stuck_signal.signal(items, now):
        async with get_session() as db:
            named += re.findall(r"№(\d+)", (await db.get(RoomTaskRow, (office_room(), key))).next_action)
        now += stuck_signal.GAP + timedelta(seconds=1)
    assert sorted(named) == [str(item["id"]) for item in items]


@pytest.mark.asyncio
async def test_number_is_not_repeated_after_thousands_of_others(sqlite_db):
    now = utc_naive_now()
    items = [{"id": n, "stage": "no_job", "age_s": 90} for n in range(1, 2501)]
    sent = {str(item["id"]): jobs.stamp(now) for item in items}
    await st.put(*stuck_signal.KEY, {"sent": {**sent, "9999": jobs.stamp(now - timedelta(days=3))}})
    assert await stuck_signal.signal(items, now) is None
    assert await stuck_signal.signal([*items, {"id": 3000, "stage": "no_job", "age_s": 90}], now)
    kept = (await st.find(*stuck_signal.KEY))["sent"]
    assert set(kept) == {*sent, "3000"}


@pytest.mark.asyncio
async def test_old_list_of_numbers_is_still_known(sqlite_db):
    now = utc_naive_now()
    await st.put(*stuck_signal.KEY, {"ids": [7]})
    assert await stuck_signal.signal([{"id": 7, "stage": "no_job", "age_s": 90}], now) is None


@pytest.mark.asyncio
async def test_stuck_pages_cover_every_number_once(sqlite_db, monkeypatch):
    found = [{"id": n, "stage": "no_job", "age_s": 90} for n in range(450, 0, -1)]
    monkeypatch.setattr(stuck, "find_stuck", AsyncMock(return_value=found))
    seen, after = [], 0
    while after is not None:
        page = (await flow.flow_report(24, after))["stuck"]
        assert page["count"] == 450 and len(page["items"]) <= flow.STUCK_PAGE
        seen += [item["id"] for item in page["items"]]
        after = page["next_after"]
    assert seen == list(range(1, 451))


@pytest.mark.asyncio
async def test_check_is_throttled(sqlite_db, monkeypatch):
    find = AsyncMock(return_value=[])
    monkeypatch.setattr(stuck, "find_stuck", find)
    assert await stuck_signal.check() is None and await stuck_signal.check() is None
    find.assert_awaited_once()
