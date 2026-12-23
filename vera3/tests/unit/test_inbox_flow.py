"""The flow report names the stage that lost time and never shows the content."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import flow, jobs, marks, recovery
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxAttemptRow, InboxItemRow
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
        samples = await marks.decision_samples(s, now - timedelta(days=1), now)
    assert [(ms, ok) for _, ms, ok in samples] == [(None, False), (900, True), (900, True), (900, True)]


@pytest.mark.asyncio
async def test_report_groups_sources_and_reads_every_stuck_page(sqlite_db, monkeypatch):
    now = utc_naive_now()
    async with sqlite_db() as s:
        s.add_all([
            EventRow(id=1, source="telegram", source_event_id="1", content_text="private", occurred_at=now,
                     metadata_={"media_kind": "photo"}, triage_status="done"),
            InboxItemRow(id=1, source_kind="event", source_ref="1", source="telegram", received_at=now, status="decided",
                         decision_ms=90_000, sla_state="late", kv_receipt={"decision": "memory", "reason": "private"}),
            InboxItemRow(id=2, source_kind="event", source_ref="2", source="gmail", received_at=now, status="decided",
                         decision_ms=2_000, sla_state="in_time", kv_receipt={"decision": "memory"}),
            InboxItemRow(id=3, source_kind="event", source_ref="3", source="gmail", received_at=now, status="decided",
                         decision_ms=40_000, sla_state="late", kv_receipt={"decision": "memory"}),
            InboxAttemptRow(item_id=3, n=1, outcome="error"), InboxAttemptRow(item_id=3, n=2, outcome="ok")])
    page = {"event_id": 7, "reason": "Разбор задержан", "received_at": (now - timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(recovery, "backlog", AsyncMock(side_effect=[
        {"items": [], "more": True, "next": 50}, {"items": [page], "more": False, "next": None}]))
    report = await flow.flow_report(24)
    assert (report["total"], report["within"], report["share_pct"]) == (3, 1, 33.3)
    assert report["sources"]["telegram"]["late"] == {"media": 1}
    assert report["sources"]["gmail"]["late"] == {"model_error": 1}
    assert [item["event_id"] for item in report["stuck"]] == [7] and report["stuck"][0]["age_s"] >= 3600
    assert recovery.backlog.await_args.args == (50,) and report["stuck_more"] is False
    assert "private" not in str(report)
