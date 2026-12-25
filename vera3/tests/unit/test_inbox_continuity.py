"""A pending decision needs a future attempt, without reviving protected work."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import continuity, dispatch, jobs, rapid, recovery, repo
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    request_clarification,
)
from vera_shared.timeutil import utc_naive_now

# Путь отката: прежние вопросы владельцу (INBOX_TRIAGE=legacy).
pytestmark = [pytest.mark.asyncio, pytest.mark.inbox_legacy]


async def setup_inbox():
    await configure()
    now = utc_naive_now()
    since = jobs.stamp(now - timedelta(hours=2))
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "unified_since": since})
    await st.put("inbox", "recovery", {"since": since})
    return now - timedelta(minutes=8)


@pytest.mark.parametrize("state", [None, "fallback", "specialist", "queued"])
async def test_pending_without_schedule_reaches_decision_once(sqlite_db, state):
    at = await setup_inbox()
    await add(sqlite_db, event(1, received_at=at))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    if state:
        await st.put(jobs.INPUT, "1", {"state": state})
    await st.put(jobs.INPUT, "99", {"state": "queued", "due": jobs.stamp(at)})
    assert not await continuity.restore_pending()
    ticket = await st.find(jobs.INPUT, "1")
    assert ticket["state"] == "queued" and ticket["due"] and ticket["rechecks"]
    await continuity.restore_pending()
    assert await st.find(jobs.INPUT, "1") == ticket
    await rapid.process_event(await lease(1, **ticket), agent=AsyncMock(return_value={"route": "memory"}))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"
    await continuity.restore_pending()
    assert (await st.find(jobs.INPUT, "1"))["state"] == "decided"


async def test_old_answer_recovered_without_copying_answer(sqlite_db):
    old = await setup_inbox() - timedelta(days=2)
    await add(sqlite_db, event(1, project="veranda", received_at=old))
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "review": True, "dispatcher_reaction": "needs_owner"})
    async with get_session() as db:
        assert await request_clarification(db, 1, "Проект?", project="veranda")
    async with get_session() as db:
        assert await answer_clarification(db, 1, "Веранда, просто сохрани")
    await st.put(jobs.INPUT, "1", {"state": "manual", "tail": True,
                                  "clarification": True, "manual_review": True})
    await continuity.restore_pending()
    ticket = await st.find(jobs.INPUT, "1")
    assert ticket["clarification"] and ticket["due"] and "tail" not in ticket
    assert "Веранда" not in str(ticket)
    await rapid.process_event(await lease(1, **ticket), agent=AsyncMock(return_value={"route": "memory"}))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"
    assert (await st.find(KIND, "1"))["status"] == "answered"


async def _question(sqlite_db, answer=True, action=True):
    at = await setup_inbox()
    await add(sqlite_db, event(1, action=action, received_at=at))
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "review": True,
                                      "dispatcher_reaction": "needs_owner", "question": "Проект?"})
    async with get_session() as db:
        assert await request_clarification(db, 1, "Проект?")
    if answer:
        async with get_session() as db:
            assert await answer_clarification(db, 1, "personal")
        receipt = await st.find(repo.RECEIPT, "1")
        assert "dispatcher_reaction" not in receipt and "question" not in receipt


async def test_answer_survives_both_workers(sqlite_db):
    await _question(sqlite_db)
    row = (await repo.events(ids=[1]))[0]
    row["owner_answer"] = "personal"
    await rapid._commit(await lease(1, clarification=True), row, {
        "route": "memory", "review": True, "_dispatcher": {
            "by": "rule:low_confidence", "reaction": "needs_owner", "item_id": 1, "attempts": []}})
    pending = await st.find(repo.RECEIPT, "1")
    assert pending["decision"] == "pending" and not pending.get("dispatcher_reaction")
    assert (await st.find(jobs.INPUT, "1"))["due"]
    assert await dispatch.save_decision(1, "memory", "?", review=True, dispatcher_reaction="needs_owner") == pending
    await rapid.process_event(await lease(1, clarification=True), agent=AsyncMock(return_value={"route": "memory"}))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"


@pytest.mark.parametrize("case", ["repeat", "no_reaction", "open", "busy", "repaired", "final",
                                  "other_room", "unresolved"])
async def test_legacy_question_repaired_once(sqlite_db, case):
    await _question(sqlite_db, case != "open")
    if case == "other_room":
        await st.put(KIND, "1", {**await st.find(KIND, "1"), "room": "another"})
    stale = {"decision": "memory", "review": case != "final", "dispatcher_reaction": "needs_owner"}
    if case == "no_reaction":
        del stale["dispatcher_reaction"]
    if case == "unresolved":
        stale["answer_unresolved"] = True
    await st.put(repo.RECEIPT, "1", stale)
    job = {"state": "existing", "clarification": True, "answer_repaired": case == "repaired"}
    if case == "busy":
        job["fence"] = "busy"
    await st.put(jobs.INPUT, "1", job)
    await continuity.restore_pending()
    ticket = await st.find(jobs.INPUT, "1")
    receipt = await st.find(repo.RECEIPT, "1")
    if case in {"repeat", "no_reaction"}:
        assert ticket["due"] and ticket["answer_repaired"] and "personal" not in str(ticket)
        assert receipt["decision"] == "pending" and not receipt.get("dispatcher_reaction")
    elif case == "repaired":
        assert ticket == {**job, "id": "1"} and receipt["answer_unresolved"] and receipt["review"]
        assert receipt["dispatcher_reaction"] == "needs_owner" and "разбирают DOT и Claude Duet" in receipt["reason"]
        assert [item["event_id"] for item in (await recovery.backlog())["items"]] == [1]
        await continuity.restore_pending()
        assert await st.find(jobs.INPUT, "1") == ticket and await st.find(repo.RECEIPT, "1") == receipt
    else:
        assert receipt == {**stale, "id": "1"} and ticket == {**job, "id": "1"}


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("closed_card", [True, False])
async def test_batch_question_keeps_an_answered_input_pending(sqlite_db, flag, closed_card):
    await _question(sqlite_db)
    receipt = await st.find(repo.RECEIPT, "1")
    if not flag:
        receipt = await st.put(repo.RECEIPT, "1", {"decision": "pending", "reason": "Повтор", "review": True,
                                                   "dispatcher_reaction": "needs_owner", "question": "Проект?"})
    if closed_card:
        await add(sqlite_db, task("closed", status="done"))
        saved = await dispatch.attach(1, "closed", "Факт")
    else:
        saved = await dispatch.save_decision(1, "memory", "?", review=True, dispatcher_reaction="needs_owner")
    assert saved == await st.find(repo.RECEIPT, "1")
    assert saved["decision"] == "pending" and saved["clarification"] is True and saved["review"] is False
    assert "dispatcher_reaction" not in saved and "question" not in saved
    if flag:
        assert saved == receipt


@pytest.mark.parametrize("change", [{}, {"status": "answered", "answer": " "},
                                    {"status": "answered", "answer": "x", "room": "another"},
                                    {"status": "answered", "answer": "x", "event_id": 2}])
async def test_question_without_its_own_answer_still_needs_the_owner(sqlite_db, change):
    await _question(sqlite_db, answer=False)
    await st.put(KIND, "1", {**await st.find(KIND, "1"), **change})
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "clarification": True})
    saved = await dispatch.save_decision(1, "memory", "?", review=True, dispatcher_reaction="needs_owner")
    assert saved["decision"] == "memory" and saved["review"] and saved["dispatcher_reaction"] == "needs_owner"


@pytest.mark.parametrize("decision", ["memory", "pending"])
@pytest.mark.parametrize("job", [None, {"state": "existing"}, {"state": "existing", "answer_attempts": 2}])
async def test_answer_is_repaired_once_without_job_flag(sqlite_db, decision, job):
    await _question(sqlite_db)
    await st.put(repo.RECEIPT, "1", {"decision": decision, "review": True, "dispatcher_reaction": "needs_owner"})
    async with get_session() as db:
        await db.delete(await db.get(Item, (jobs.INPUT, "1")))
    if job:
        await st.put(jobs.INPUT, "1", job)
    await continuity.restore_pending()
    ticket, receipt = await st.find(jobs.INPUT, "1"), await st.find(repo.RECEIPT, "1")
    assert ticket["due"] and ticket["clarification"] and "personal" not in str(ticket)
    assert ticket.get("answer_attempts") == (job or {}).get("answer_attempts")
    assert receipt["decision"] == "pending" and receipt["clarification"] and not receipt["review"]
    await continuity.restore_pending()
    assert await st.find(jobs.INPUT, "1") == ticket and await st.find(repo.RECEIPT, "1") == receipt
    if ticket.get("answer_attempts"):
        # The spent attempts still count, so one more unusable result is the last.
        agent = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"})
        await rapid.process_event(await lease(1, **ticket), agent=agent)
        assert (await st.find(repo.RECEIPT, "1"))["answer_unresolved"]
        assert not (await st.find(jobs.INPUT, "1")).get("due")
        assert (await st.find(KIND, "1"))["status"] == "answered"


async def test_open_questions_do_not_hide_a_stuck_answer(sqlite_db):
    at = await setup_inbox()
    stuck = continuity.PAGE + 5
    await add(sqlite_db, *(event(i, received_at=at) for i in range(1, stuck + 1)))
    for i in range(1, stuck + 1):
        await st.put(repo.RECEIPT, str(i), {"decision": "memory" if i % 2 else "pending", "review": True,
                                            "dispatcher_reaction": "needs_owner"})
        await st.put(KIND, str(i), {"room": "main", "event_id": i, "status": "open", "question": "Проект?"})
    await st.put(KIND, str(stuck), {"room": "main", "event_id": stuck, "status": "answered", "answer": "personal"})
    assert await continuity.restore_pending() == 0
    assert [row["id"] for row in await st.rows(jobs.INPUT)] == [str(stuck)]


async def test_unusable_answer_ends_in_a_visible_state(sqlite_db):
    await _question(sqlite_db)
    agent, spent = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"}), {}
    for attempt in range(1, rapid.ANSWER_ATTEMPTS + 1):
        await rapid.process_event(await lease(1, clarification=True, rechecks=attempt, **spent), agent=agent)
        job, receipt = await st.find(jobs.INPUT, "1"), await st.find(repo.RECEIPT, "1")
        spent = {"answer_attempts": job["answer_attempts"]}
        final = attempt == rapid.ANSWER_ATTEMPTS
        assert receipt["decision"] == ("memory" if final else "pending")
        assert bool(job.get("due")) != final and bool(receipt.get("answer_unresolved")) == final
        assert bool((await recovery.backlog())["items"]) == final
    assert receipt["review"] and receipt["dispatcher_reaction"] == "needs_owner" and not receipt["task_id"]
    [left] = (await recovery.backlog())["items"]
    assert left["event_id"] == 1 and left["final"] and not left["can_retry"]
    with pytest.raises(HTTPException):
        await recovery.retry_one(1)
    await continuity.restore_pending()
    assert await st.find(jobs.INPUT, "1") == job and await st.find(repo.RECEIPT, "1") == receipt
    assert (await st.find(KIND, "1"))["status"] == "answered"


async def test_model_outage_does_not_spend_an_answer_attempt(sqlite_db):
    await _question(sqlite_db, action=False)
    failed = AsyncMock(side_effect=TimeoutError)
    for rechecks in range(rapid.ANSWER_ATTEMPTS + 1):
        await rapid.process_event(await lease(1, clarification=True, rechecks=rechecks), agent=failed, target_s=60)
        job, receipt = await st.find(jobs.INPUT, "1"), await st.find(repo.RECEIPT, "1")
        assert job["due"] and "answer_attempts" not in job
        assert receipt["decision"] == "pending" and not receipt.get("answer_unresolved")
    assert failed.await_count == rapid.ANSWER_ATTEMPTS + 1


# The live dispatcher reports an outage as this decision instead of raising an error.
OUTAGE = {"route": "memory", "linked": None, "review": True, "save": True, "project": "personal", "brief": "",
          "policy": None, "question": "Как поступить с этим сообщением?",
          "_dispatcher": {"item_id": 1, "by": "rule:model_unavailable", "confidence": None,
                          "reaction": "needs_owner", "attempts": [], "served_model": None}}


async def test_outage_decision_does_not_spend_an_answer_attempt(sqlite_db):
    await _question(sqlite_db)
    for rechecks in range(rapid.ANSWER_ATTEMPTS + 1):
        agent = AsyncMock(side_effect=lambda *_: {**OUTAGE})
        await rapid.process_event(await lease(1, clarification=True, rechecks=rechecks), agent=agent)
        job, receipt = await st.find(jobs.INPUT, "1"), await st.find(repo.RECEIPT, "1")
        assert agent.await_count == 1 and job["due"] and not job.get("answer_attempts")
        assert receipt["decision"] == "pending" and not receipt["review"]
        assert not receipt.get("dispatcher_reaction") and not receipt.get("answer_unresolved")
        assert "Модель временно недоступна" in receipt["reason"]
    await rapid.process_event(await lease(1, clarification=True), agent=AsyncMock(return_value={"route": "memory"}))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"


async def test_changed_rules_do_not_spend_an_answer_attempt(sqlite_db):
    await _question(sqlite_db)
    for number in range(rapid.ANSWER_ATTEMPTS + 1):
        async def agent(row, budget, version=number):
            await st.put(policy.PROJECT_RULES_KIND, "personal", {"text": f"Правила, версия {version}"})
            return {"route": "ops"}

        await rapid.process_event(await lease(1, clarification=True, rechecks=number), agent=agent)
        job, receipt = await st.find(jobs.INPUT, "1"), await st.find(repo.RECEIPT, "1")
        assert job["due"] and not job.get("answer_attempts")
        assert receipt["decision"] == "pending" and not receipt["task_id"]
        assert "Правила или проект изменились" in receipt["reason"]


async def test_guards_and_rotation(sqlite_db, monkeypatch):
    at = await setup_inbox()
    await add(sqlite_db, *(event(i, received_at=at) for i in range(1, 12)),
              event(12, received_at=at - timedelta(days=1)), event(13, received_at=at, source="slack"),
              event(14, received_at=at, status="hidden"), event(15, received_at=utc_naive_now()),
              task("vera-inbox-11", status="done"), event(16, received_at=at))
    for i in range(1, 17):
        await st.put(repo.RECEIPT, str(i), {"decision": "pending"})
    for i, extra in enumerate([{"fence": "busy"}, {"due": jobs.stamp(at)}, {"tail": True},
                               {"manual_review": True}, {"revisit": {"source": 5}}], 1):
        await st.put(jobs.INPUT, str(i), {"state": "fallback", **extra})
    for i, extra in enumerate([{"tx_id": 11}, {"task_id": "linked"}, {"owner_action_id": 9},
                               {"review": True}], 6):
        await st.put(repo.RECEIPT, str(i), {"decision": "pending", **extra})
    await st.put(KIND, "10", {"room": "main", "status": "open"})
    monkeypatch.setattr(continuity, "PAGE", 3)
    cursor = 0
    for _ in range(8):
        cursor = await continuity.restore_pending(cursor)
        if not cursor:
            break
    assert cursor == 0
    assert [r["id"] for r in await st.rows(jobs.INPUT) if r.get("restored_at")] == ["16"]


async def test_bad_row_paused_and_live_reservation(sqlite_db, monkeypatch):
    at = await setup_inbox()
    await add(sqlite_db, event(1, received_at=at), event(2, received_at=at))
    for key in ("1", "2"):
        await st.put(repo.RECEIPT, key, {"decision": "pending"})
    cfg = await st.find("inbox", "config")
    for guard in ({"fast_paused": True}, {"enabled": False}, {"ids": [1, 2]}):
        await st.put("inbox", "config", {**cfg, **guard})
        await continuity.restore_pending()
        assert not await st.rows(jobs.INPUT)
    await st.put("inbox", "config", cfg)
    restore = continuity._restore

    async def fail_first(ident, now):
        if ident == 1:
            raise ValueError()
        return await restore(ident, now)

    monkeypatch.setattr(continuity, "_restore", fail_first)
    await continuity.restore_pending()
    assert not await st.find(jobs.INPUT, "1")
    assert (await st.find(jobs.INPUT, "2"))["due"]


async def test_busy_queue_can_settle_without_replaying_history(sqlite_db):
    old = await setup_inbox() - timedelta(days=3)
    await add(sqlite_db, event(1, source="slack", received_at=old), event(2, received_at=old))
    for key in ("1", "2"):
        await st.put(repo.RECEIPT, key, {"decision": "pending"})
    await st.put(jobs.INPUT, "1", {"state": "excluded"})
    await st.put(jobs.INPUT, "99", {"state": "queued", "due": jobs.stamp(old)})
    marker = await st.find("inbox", "recovery")
    await st.put("inbox", "recovery", {**marker, "before": 201})
    assert not await recovery.recover_one()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "work"
    assert (await st.find(repo.RECEIPT, "2"))["decision"] == "pending"
    assert (await st.find("inbox", "recovery"))["before"] == 201
    assert not await st.find(jobs.INPUT, "2")
