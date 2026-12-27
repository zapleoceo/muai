"""Only automatic historical replay excludes protected projects."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import recovery
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import literal
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import job_lease, jobs, policy
from vera_shared.inbox.clarification import answer_clarification, request_clarification
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _setup():
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    return now - timedelta(days=2)


async def test_history_uses_independent_project_evidence(sqlite_db, monkeypatch):
    old = await _setup()
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "pay+venue@example.org")
    sender = {"from": "Known <known@example.org>"}
    rows = [
        event(1, project=" SIM "), event(2, project="Веранда"),
        event(3, meta={"project": "veranda"}), event(4), event(5), event(6),
        event(7, source="gmail", meta={"cc": "Pay <PAY+venue@example.org>"}),
        event(8, source="gmail", account="box@example.org", meta=sender),
        event(9, meta={"chat_id": -101}),
        event(10, meta={"sender_id": "5683180860", "sender_username": "@autopay_telebot",
                        "direction": "received"}),
        event(11), event(12), event(13),
        event(14, source="gmail", meta={"subject": "SIM, Veranda, pay+venue@example.org"}),
    ]
    rows[3].triage_metadata = {"project": "sim"}
    for row in rows:
        row.received_at = old
        await st.put(repo.RECEIPT, str(row.id), {"decision": "pending"})
    await add(sqlite_db, *rows, ProjectMembershipRow(kind="chat", key="101", project="SIM", source="test"),
              InboxItemRow(source_kind="event", source_ref="12", kv_receipt={"project": "veranda"}))
    await st.put(repo.RECEIPT, "5", {"decision": "pending", "policy": {"project": "sim"}})
    await st.put(repo.RECEIPT, "6", {"decision": "pending", "passport": {"project": "VERANDA"}})
    await st.put(policy.SOURCE_KIND, policy.source_identity("gmail", "box@example.org", sender),
                 {"project": "SIM"})
    await st.put(policy.EVENT_KIND, "11", {"project": "veranda"})
    await st.put(repo.RECEIPT, "13", {"decision": "pending", "project": "SIM"})
    assert [i["event_id"] for i in (await recovery.backlog(historical=True))["items"]] == [14]
    for ident in range(1, 14):
        with pytest.raises(HTTPException) as exc:
            await recovery.retry_one(ident, tail=True)
        assert exc.value.status_code == 409
        assert not await st.find(jobs.INPUT, str(ident))
    assert await recovery.recover_one()
    assert (await st.find(jobs.INPUT, "14"))["tail"]
    assert await recovery.retry_one(1) == {"queued": True}
    assert (await st.find(jobs.INPUT, "1"))["manual_retry"]


async def test_tail_rechecks_after_listing_and_before_reservation(sqlite_db, monkeypatch):
    old = await _setup()
    await add(sqlite_db, event(1, received_at=old), event(2, received_at=old))
    for ident in ("1", "2"):
        await st.put(repo.RECEIPT, ident, {"decision": "memory", "review": True})
    assert len((await recovery.backlog(historical=True))["items"]) == 2
    await recovery.retry_one(2, tail=True)
    async with sqlite_db() as db:
        for ident in (1, 2):
            (await db.get(EventRow, ident)).project = "veranda"
    with pytest.raises(HTTPException):
        await recovery.retry_one(1, tail=True)
    assert (await st.find(repo.RECEIPT, "1"))["review"]
    monkeypatch.setattr(job_lease, "DUE_NOW", literal("9999"))
    assert await jobs.reserve(jobs.INPUT) is None
    held = await st.find(jobs.INPUT, "2")
    assert held["manual_review"] and "due" not in held and "fence" not in held
    assert await recovery.retry_one(2) == {"queued": True}
    assert (await jobs.reserve(jobs.INPUT))["manual_retry"]


async def test_protected_page_advances_without_replaying_or_rewriting_it(sqlite_db):
    old = await _setup()
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "unified_since": jobs.stamp(old)})
    await add(sqlite_db, event(1, received_at=old),
              *(event(n, received_at=old, project="veranda") for n in range(2, 52)))
    assert not await recovery.recover_one()
    marker = await st.find("inbox", "recovery")
    assert marker["before"] == 2
    assert not await st.rows(jobs.INPUT)
    await st.put("inbox", "recovery", {**marker, "next": ""})
    assert await recovery.recover_one()
    assert (await st.find(jobs.INPUT, "1"))["tail"]


async def test_tail_rechecks_before_agent_and_write_without_changing_live_intake(sqlite_db):
    await _setup()
    await add(sqlite_db, event(1, project="sim"), event(2, project="veranda"),
              event(3, project="sim", meta={"notification": True}, received_at=utc_naive_now()))
    agent = AsyncMock(return_value={"route": "memory"})
    await rapid.process_event(await lease(1, tail=True), agent=agent)
    agent.assert_not_awaited()
    await rapid._commit(await lease(2, tail=True), {"id": 2}, {"route": "memory", "project": "personal"})
    for ident in ("1", "2"):
        assert not await st.find(repo.RECEIPT, ident)
        assert (await st.find(jobs.INPUT, ident))["manual_review"]
    await rapid.process_event(await lease(3), agent=agent)
    assert (await st.find(repo.RECEIPT, "3"))["decision"] == "memory"


async def test_owner_answer_resumes_protected_tail_instead_of_parking_it(sqlite_db):
    old = await _setup()
    await add(sqlite_db, event(1, project="veranda", received_at=old))
    await lease(1, tail=True, rechecks=2, manual_review=True)
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "review": True})
    async with get_session() as db:
        assert await request_clarification(db, 1, "Чей это заказ?", project="veranda")
    async with get_session() as db:
        assert await answer_clarification(db, 1, "Это Веранда, просто сохрани")
    job = await st.find(jobs.INPUT, "1")
    assert job["clarification"] and not job.get("tail") and not job.get("manual_review")
    agent = AsyncMock(return_value={"route": "memory", "project": "veranda"})
    await rapid.process_event(await lease(1, **{k: v for k, v in job.items() if k != "fence"}), agent=agent)
    agent.assert_awaited_once()
    assert (await st.find(jobs.INPUT, "1"))["state"] != "manual"
