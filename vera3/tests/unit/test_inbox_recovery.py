"""End-to-end dispatcher cases on synthetic local events. No external channels."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import dispatch, jobs, rapid, recovery, repo, worker
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from server_dispatcher import live
from sqlalchemy import literal, select
from test_inbox_dispatch import add, event
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox.clarification import answer_clarification, request_clarification
from vera_shared.timeutil import utc_naive_now

# Путь отката: ожидания записаны для INBOX_TRIAGE=legacy (пакетный разбор, прежние вопросы владельцу).
pytestmark = [pytest.mark.asyncio, pytest.mark.inbox_legacy]


async def configure():
    cfg = await worker.configure(True)
    await st.put("inbox", "config", {**cfg, "fast_dispatch": True})


async def lease(ident, **fields):
    return await st.put(jobs.INPUT, str(ident), {"state": "queued", "fence": "synthetic", **fields})


async def test_pending_retries_retain_original_sla_and_offer_manual_after_exhaustion(sqlite_db):
    await configure()
    old = utc_naive_now() - timedelta(hours=1)
    await add(sqlite_db, event(1, action=False, status="error", received_at=old))
    failed = AsyncMock(side_effect=TimeoutError)
    ticket = await lease(1)
    for run in range(3):
        await rapid.process_event(ticket, agent=failed, target_s=60)
        saved = await st.find(jobs.INPUT, "1")
        assert saved["state"] == "fallback" and saved["due"]
        assert bool(saved.get("manual_review")) == (run == 2)
        if run < 2:
            ticket = await lease(1, rechecks=saved["rechecks"])
    assert all(call.args[1] > 0 for call in failed.await_args_list)
    assert (await st.find(repo.RECEIPT, "1"))["late"]
    assert [r["event_id"] for r in (await recovery.backlog())["items"]] == [1]
    assert await recovery.retry_one(1) == {"queued": True}
    with pytest.raises(HTTPException):
        await recovery.retry_one(1)
    await rapid.process_event(await lease(1, manual_retry=True), agent=AsyncMock(return_value={"route": "memory"}))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"
    assert not (await recovery.backlog())["items"]


async def test_cutover_never_replays_old_or_work_messages(sqlite_db):
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    await add(sqlite_db, event(1, received_at=now - timedelta(seconds=1)),
              event(2, source="slack", received_at=now - timedelta(seconds=1)))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    await st.put(repo.RECEIPT, "2", {"decision": "pending"})
    agent = AsyncMock()
    await worker.tick()
    assert [r["event_id"] for r in (await recovery.backlog())["items"]] == [1]
    with pytest.raises(HTTPException):
        await recovery.retry_one(2)
    await rapid.process_event(await lease(2), agent=agent)
    agent.assert_not_awaited()


@pytest.mark.parametrize("seen", [False, True])
async def test_skipped_input_never_keeps_a_provisional_receipt(sqlite_db, seen):
    await configure()
    await add(sqlite_db, event(1, source="slack"))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    agent = AsyncMock()
    await rapid.process_event(await lease(1, rechecks=1) if seen else await lease(1), agent=agent)
    agent.assert_not_awaited()
    assert (await st.find(jobs.INPUT, "1"))["state"] == "excluded"
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "work"


async def test_an_empty_result_without_a_reason_is_rechecked_not_closed(sqlite_db):
    await configure()
    await add(sqlite_db, event(1))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    await rapid._commit(await lease(1), {"id": 1}, {})
    job = await st.find(jobs.INPUT, "1")
    assert job["state"] == "specialist" and job["due"]


@pytest.mark.parametrize("state", ["excluded", "fallback"])
async def test_recovery_settles_orphans_without_a_due(sqlite_db, state):
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    old = now - timedelta(days=1)
    await add(sqlite_db, event(1, source="slack", received_at=old), event(2, received_at=old))
    for ident in ("1", "2"):
        await st.put(repo.RECEIPT, ident, {"decision": "pending"})
    await st.put(jobs.INPUT, "1", {"state": state})
    await st.put(jobs.INPUT, "2", {"state": "manual"})
    await recovery.settle_skipped()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "work"
    assert (await st.find(repo.RECEIPT, "2"))["decision"] == "pending"


async def test_settling_reaches_old_orphans_behind_full_pages(sqlite_db, monkeypatch):
    """Hidden rows get an outcome too; rows that must stay pending do not hide older ones."""
    await configure()
    monkeypatch.setattr(recovery, "SETTLE_PAGE", 2)
    await st.put("inbox", "recovery", {"since": jobs.stamp(utc_naive_now())})
    await add(sqlite_db, event(100, source="slack"), event(101, status="hidden"),
              event(102), event(103), event(104))
    for ident in range(100, 105):
        await st.put(repo.RECEIPT, str(ident), {"decision": "pending"})
        await st.put(jobs.INPUT, str(ident), {"state": "excluded"})
    for _ in range(3):
        await recovery.recover_one()
        marker = await st.find("inbox", "recovery")
        await st.put("inbox", "recovery", {**marker, "next": ""})
    decided = {n: (await st.find(repo.RECEIPT, str(n)))["decision"] for n in range(100, 105)}
    assert decided == {100: "work", 101: "memory", 102: "pending", 103: "pending", 104: "pending"}
    assert marker["settle_before"] == ""


async def test_historical_payment_retry_is_not_delegated_to_a_handler_that_cannot_see_it(sqlite_db, monkeypatch):
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    await add(sqlite_db, event(1, received_at=now - timedelta(days=1)))
    monkeypatch.setattr(rapid.payments, "payment_notice", lambda row: True)
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    ticket = await lease(1, manual_retry=True, at=jobs.stamp(now))
    await rapid.process_event(ticket, agent=AsyncMock(return_value={"route": "memory"}))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"


async def test_follow_up_notice_is_written_once_without_copying_the_message(sqlite_db):
    await configure()
    await add(sqlite_db, event(1), event(2))
    key = (await dispatch.enqueue(1))["task_id"]
    target = AsyncMock(return_value={"route": "linked", "linked": key})
    await rapid.process_event(await lease(2), agent=target)
    assert (await st.find(repo.RECEIPT, "2"))["task_id"] == key
    await rapid.process_event(await lease(2), agent=target)
    await dispatch.attach(2, key, "same")
    async with sqlite_db() as db:
        rows = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "info")))
        assert len(rows) == 1 and rows[0].task_id == key
        assert "private" not in rows[0].body and "#event:2" in rows[0].body


async def test_project_question_reply_and_spam_guard(sqlite_db):
    await configure()
    await add(sqlite_db, event(1, project=None), event(2, project=None, action=False, meta={"bulk": True}))
    agent = AsyncMock(return_value={"route": "ask", "question": "Что предпринять?"})
    for ident in (1, 2):
        await rapid.process_event(await lease(ident), agent=agent)
    agent.assert_not_awaited()
    assert (await st.find(repo.RECEIPT, "1"))["clarification"]
    assert not await st.find("inbox_clarification", "2")
    async with sqlite_db() as db:
        assert await answer_clarification(db, 1, "personal")
    await rapid.process_event(await lease(1, clarification=True), agent=agent)
    assert agent.await_args.args[0]["owner_answer"] == "personal"
    result = await st.find(repo.RECEIPT, "1")
    assert result["decision"] == "pending" and result["clarification"] and not result["review"]
    assert (await st.find("inbox_clarification", "1"))["status"] == "answered"


async def test_payment_notice_resumes_using_the_stored_answer_even_without_receipt_marker(sqlite_db):
    await configure()
    paid = event(1)
    paid.content_text = "Payment received"
    await add(sqlite_db, paid)
    async with sqlite_db() as db:
        assert await request_clarification(db, 1, "К какому проекту относится?", project="personal")
        assert await answer_clarification(db, 1, "personal")
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "reaction": "payment_notice"})
    unresolved = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"})
    await rapid.process_event(await lease(1, clarification=True, rechecks=3), agent=unresolved)
    assert unresolved.await_args.args[0]["owner_answer"] == "personal"
    receipt = await st.require(repo.RECEIPT, "1")
    assert receipt["decision"] == "pending" and receipt["clarification"] and not receipt["review"]
    finance = AsyncMock(return_value={"route": "to_finance"})
    await rapid.process_event(await lease(1, clarification=True, rechecks=4), agent=finance)
    assert finance.await_args.args[0]["owner_answer"] == "personal"
    receipt = await st.require(repo.RECEIPT, "1")
    assert receipt["decision"] == "memory" and receipt["reaction"] == "finance"


async def test_explicit_memory_only_reply_does_not_require_a_project(sqlite_db):
    await configure()
    paid = event(1, project="other")
    paid.content_text = "Payment received"
    await add(sqlite_db, paid)
    async with sqlite_db() as db:
        assert await request_clarification(db, 1, "К какому проекту относится?")
        assert await answer_clarification(
            db, 1, "Все сообщения этой группы — просто читать и записывать важные факты. Это публичная группа.")
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "reaction": "payment_notice"})
    agent = AsyncMock()
    await rapid.process_event(await lease(1, clarification=True, rechecks=3), agent=agent)
    agent.assert_not_awaited()
    receipt = await st.require(repo.RECEIPT, "1")
    assert receipt["decision"] == "memory" and receipt["save"] and not receipt["task_id"]
    assert (await st.require(jobs.INPUT, "1"))["state"] == "decided"


async def test_policy_change_stops_issue_and_pm_gates_tech(sqlite_db):
    await configure()
    await add(sqlite_db, event(1), event(2), event(3))

    async def changed(*_):
        await dispatch.set_owner_rules("Уточнить проект")
        return {"route": "tech"}

    await rapid.process_event(await lease(1), agent=changed)
    assert (await st.find(repo.RECEIPT, "1"))["clarification"]
    await rapid.process_event(await lease(2), agent=AsyncMock(return_value={"route": "tech"}))
    assert (await st.find(repo.RECEIPT, "2"))["pm_preparing"]
    assert not (await st.find("office_pm", "vera-inbox-2"))["trusted"]
    await rapid.process_event(await lease(3), agent=AsyncMock(return_value={"route": "to_finance"}))
    receipt = await st.find(repo.RECEIPT, "3")
    assert receipt["reaction"] == "finance" and not receipt["task_id"]
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomTaskRow)))


async def test_tail_throttled_across_workers_and_no_historical_push(sqlite_db):
    await configure()
    now = utc_naive_now()
    old = now - timedelta(days=14)
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    await add(sqlite_db, *(event(i, at=old, received_at=old, project=None) for i in (1, 2, 3)))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    await st.put(repo.RECEIPT, "2", {"decision": "memory", "review": True})
    await st.put(repo.RECEIPT, "3", {"decision": "memory", "review": True, "clarification": True})
    assert await recovery.recover_one()
    assert not await recovery.recover_one()
    [job] = await st.rows(jobs.INPUT)
    assert job["id"] == "2" and job["tail"] and not job["manual_retry"]
    await rapid.process_event(await lease(2, tail=True), agent=AsyncMock())
    assert (await st.find("inbox_clarification", "2"))["delivery"] == "manual"
    marker = await st.find("inbox", "recovery")
    await st.put("inbox", "recovery", {**marker, "next": ""})
    assert await recovery.recover_one()
    assert (await st.find(jobs.INPUT, "1"))["tail"]
    assert not await st.find(jobs.INPUT, "3")


async def test_same_batch_link_waits_for_pm_and_publishes_once(sqlite_db, monkeypatch):
    from dashboard.console import office_pm
    from office_pm_helpers import subscription

    await configure()
    await add(sqlite_db, event(1), event(2))
    await rapid.process_event(await lease(1), agent=AsyncMock(return_value={"route": "tech"}))
    key = (await st.find(repo.RECEIPT, "1"))["task_id"]
    await rapid.process_event(await lease(2), agent=AsyncMock(return_value={"route": "linked", "linked": key}))
    assert (await st.find(repo.RECEIPT, "2"))["pm_preparing"]
    subscription(monkeypatch)
    monkeypatch.setattr(office_pm.selection, "select_executor",
                        AsyncMock(return_value=("Acer_Office", "dot", "free")))
    assert await office_pm.tick()
    assert not (await st.find(repo.RECEIPT, "2"))["pm_preparing"]
    async with sqlite_db() as db:
        rows = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "info")))
        assert len(rows) == 1 and rows[0].task_id == key and "#event:2" in rows[0].body


async def test_historical_needs_owner_protects_finance_closed_and_open_questions(sqlite_db):
    await configure()
    now = utc_naive_now()
    old = now - timedelta(days=2)
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    await add(sqlite_db, *(event(i, received_at=old) for i in range(1, 6)))
    for i in range(1, 6):
        await st.put(repo.RECEIPT, str(i), {"decision": "memory", "dispatcher_reaction": "needs_owner"})
        await st.put(jobs.INPUT, str(i), {"state": "decided"})
    await st.put("inbox_clarification", "4", {"status": "open"})
    await add(sqlite_db, InboxItemRow(source_kind="event", source_ref="2", tx_id=20),
              InboxItemRow(source_kind="event", source_ref="3", status="closed"),
              InboxItemRow(source_kind="event", source_ref="5", reaction="to_finance"))
    assert [r["event_id"] for r in (await recovery.backlog())["items"]] == [1]
    for protected in range(2, 6):
        with pytest.raises(HTTPException):
            await recovery.retry_one(protected)
    assert await recovery.recover_one()
    assert (await st.find(jobs.INPUT, "1"))["tail"]
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "pending"


async def test_owner_review_overrides_task_and_missing_confidence_never_assigns(sqlite_db, monkeypatch):
    await configure()
    await add(sqlite_db, event(1), event(2))
    await rapid.process_event(await lease(1), agent=AsyncMock(return_value={"route": "ops", "review": True}))
    monkeypatch.setattr(dispatch, "chat_async", AsyncMock(return_value=(
        '{"items":[{"id":2,"action":"new_task","route":"tech"}]}', {})))
    await dispatch.process(await repo.events(ident=2))
    for key in ("1", "2"):
        receipt = await st.find(repo.RECEIPT, key)
        assert receipt["clarification"] and not receipt.get("task_id")
    assert not await st.rows("office_pm")


async def test_manual_retry_does_not_steal_a_live_retry_lease(sqlite_db):
    await configure()
    await add(sqlite_db, event(1))
    await lease(1, manual_review=True, due=jobs.stamp(utc_naive_now() + timedelta(minutes=1)))
    with pytest.raises(HTTPException) as exc:
        await recovery.retry_one(1)
    assert exc.value.status_code == 409
    assert (await st.find(jobs.INPUT, "1"))["fence"] == "synthetic"


async def test_backlog_candidates_cover_exact_window_and_keys_outside_it(sqlite_db):
    await configure()
    stop = utc_naive_now().replace(microsecond=0)
    start = stop - timedelta(days=1)
    old = start - timedelta(seconds=1)
    await st.put("inbox", "config", {"unified_since": jobs.stamp(start)})
    await st.put("inbox", "recovery", {"since": jobs.stamp(stop)})
    await add(sqlite_db, *(event(n, received_at=at)
                           for n, at in enumerate((old, start, stop, old, stop, start), 1)))
    for key in ("invalid", "9999999999999999999", "-9223372036854775809", "4", "6"):
        await st.put(repo.RECEIPT, key, {"decision": "pending"})
    for key in ("5", "6"):
        await st.put(jobs.INPUT, key, {"manual_review": True})
    assert [x["event_id"] for x in (await recovery.backlog())["items"]] == [6, 5, 4, 2]
    assert [x["event_id"] for x in (await recovery.backlog(before=5))["items"]] == [4, 2]
    assert [x["event_id"] for x in (await recovery.backlog(historical=True))["items"]] == [4, 2]


async def test_a_long_outage_never_pauses_an_input_for_more_than_a_quarter_of_an_hour(sqlite_db):
    await configure()
    await add(sqlite_db, event(1, action=False, status="error"))
    failed = AsyncMock(side_effect=TimeoutError)
    pauses, rechecks = [], 0
    for _ in range(7):
        started = utc_naive_now()
        await rapid.process_event(await lease(1, rechecks=rechecks), agent=failed, target_s=60)
        saved = await st.find(jobs.INPUT, "1")
        pauses.append(round((datetime.fromisoformat(saved["due"]) - started).total_seconds() / 60))
        rechecks = saved["rechecks"]
    assert pauses == [1, 2, 4, 8, 15, 15, 15] and rechecks == 7
    for failures in (4, 9):
        ticket = await lease(1, at=jobs.stamp(utc_naive_now()), failures=failures, rechecks=rechecks)
        await jobs.retry(jobs.INPUT, ticket, TimeoutError())
        due = datetime.fromisoformat((await st.find(jobs.INPUT, "1"))["due"])
        assert timedelta(minutes=14) < due - utc_naive_now() <= timedelta(minutes=15)


async def test_a_process_that_dies_in_every_attempt_spends_the_attempts(sqlite_db, monkeypatch):
    await configure()
    monkeypatch.setattr(jobs, "DUE_NOW", literal("9999"))
    await st.put(jobs.INPUT, "1", {"id": "1", "state": "queued", "due": jobs.stamp(utc_naive_now())})
    # Nobody finishes the ticket: each reserve finds the expired lease of a dead process.
    assert "failures" not in await jobs.reserve(jobs.INPUT)
    for failures in range(1, 5):
        ticket = await jobs.reserve(jobs.INPUT)
        assert ticket["failures"] == failures and ticket["fence"] and ticket["state"] == "queued"
    for failures in (5, 6):
        assert await jobs.reserve(jobs.INPUT) is None
        saved = await st.find(jobs.INPUT, "1")
        assert (saved["state"], saved["failures"], saved["error"]) == ("fallback", failures, "LeaseExpired")
        assert "fence" not in saved
        pause = datetime.fromisoformat(saved["due"]) - utc_naive_now()
        assert timedelta(seconds=50) < pause <= timedelta(minutes=failures - 4)
        # A calm pause is not a failure: the next attempt starts and dies again.
        assert (await jobs.reserve(jobs.INPUT))["failures"] == failures


async def _due(ident, minutes_ago, **fields):
    due = jobs.stamp(utc_naive_now() - timedelta(minutes=minutes_ago))
    await st.put(jobs.INPUT, str(ident), {"id": str(ident), "state": "queued", "due": due, **fields})


async def test_new_inputs_go_before_repeats_and_repeats_still_advance(sqlite_db, monkeypatch):
    await configure()
    monkeypatch.setattr(jobs, "DUE_NOW", literal("9999"))
    monkeypatch.setattr(jobs, "_by_rank", 0, raising=False)
    for ident in range(1, 6):
        await _due(ident, 60 - ident, state="fallback", rechecks=4, manual_review=True)
    await _due(20, 10, state="specialist", rechecks=1)
    for ident in range(30, 36):
        await _due(ident, 1, tail=False)
    picked = []
    for _ in range(12):
        picked.append((await jobs.reserve(jobs.INPUT))["id"])
        await st.put(jobs.INPUT, picked[-1], {"state": "existing"})
    assert picked == ["30", "31", "32", "1", "33", "34", "35", "2", "20", "3", "4", "5"]


async def test_a_planned_stop_spends_no_attempt(sqlite_db, monkeypatch):
    await configure()
    monkeypatch.setattr(jobs, "DUE_NOW", literal("9999"))
    await add(sqlite_db, event(1))
    await _due(1, 0, at=jobs.stamp(utc_naive_now()))

    async def blinking(ports, ticket, row, budget):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(live, "decide_row", blinking)
    for _ in range(jobs.QUICK_FAILURES + 1):
        started = asyncio.Event()
        ticket = await jobs.reserve(jobs.INPUT)
        attempt = asyncio.create_task(live._handle(None, ticket))
        async with asyncio.timeout(5):
            await started.wait()
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
        saved = await st.find(jobs.INPUT, "1")
        assert saved["state"] == "queued" and saved["due"] <= jobs.stamp(utc_naive_now())
        assert "fence" not in saved and "failures" not in saved
    # A stop never touches the lease of the next attempt.
    current = await jobs.reserve(jobs.INPUT)
    await jobs.give_back(ticket)
    assert (await st.find(jobs.INPUT, "1"))["fence"] == current["fence"]
