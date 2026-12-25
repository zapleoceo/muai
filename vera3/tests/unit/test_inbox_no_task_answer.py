"""A plain "no task" answer closes the input by itself. Anything else stays with the owner."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import continuity, dispatch, jobs, rapid, recovery, repo
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from test_inbox_continuity import setup_inbox
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add, event
from test_inbox_recovery import lease
from vera_shared.db.engine import get_session
from vera_shared.inbox.answer_intent import NO_TASK_REASON, is_no_task_answer
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    request_clarification,
)
from vera_shared.office.intake_common import office_room

# Путь отката: прежние вопросы владельцу и модель dispatch.decide (INBOX_TRIAGE=legacy).
pytestmark = pytest.mark.inbox_legacy
CLEAR = "информация Veranda без задачи"
UNCLEAR = "информация, но проверь оплату"


@pytest.mark.parametrize("text", [
    CLEAR, "Без задачи", "это не задача", "Просто информация.", "для информации",
    "ничего не делать", "в память", "Ок, к сведению", "просто сохрани в память",
    "Веранда — для информации, без карточки", "задача не нужна",
])
def test_clear_answers(text):
    assert is_no_task_answer(text)


@pytest.mark.parametrize("text", [
    "", " ", None, "не без задачи", "не просто информация", "это не информация", "не в память",
    UNCLEAR, "без задачи, проверь оплату", "информация, ответь гостю", "без задачи?",
    "информация, сумма 500000", "в память до пятницы", "без задачи, срок завтра",
    "без задачи, но позвони", "personal", "Веранда", "информация $", "без задачи 12.01",
    "не задача, а поручение", "без задачи если не оплатят",
])
def test_unclear_answers(text):
    assert not is_no_task_answer(text)


async def _answered(sqlite_db, ident, answer, **kw):
    await add(sqlite_db, event(ident, received_at=kw.pop("at")))
    await st.put(repo.RECEIPT, str(ident), {"decision": "memory", "review": True,
                                              "dispatcher_reaction": "needs_owner"})
    async with get_session() as db:
        assert await request_clarification(db, ident, "Что сделать?")
    async with get_session() as db:
        assert await answer_clarification(db, ident, answer)


@pytest.mark.asyncio
async def test_clear_answer_after_ask_is_applied(sqlite_db):
    await _answered(sqlite_db, 1, CLEAR, at=await setup_inbox())
    agent = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"})
    await rapid.process_event(await lease(1, clarification=True), agent=agent)
    receipt, job = await st.find(repo.RECEIPT, "1"), await st.find(jobs.INPUT, "1")
    assert receipt["decision"] == "memory" and receipt["reason"] == NO_TASK_REASON
    assert not receipt["review"] and not receipt.get("answer_unresolved") and not receipt["task_id"]
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["reaction"] == "memory"
    assert not job.get("due") and not job.get("answer_attempts")
    assert (await st.find(KIND, "1"))["status"] == "answered"
    assert "Veranda" not in str(receipt) and "Veranda" not in str(job)
    assert not (await recovery.backlog())["items"]


@pytest.mark.parametrize("answer", ["не без задачи", UNCLEAR])
@pytest.mark.asyncio
async def test_unclear_answer_keeps_the_attempts(sqlite_db, answer):
    await _answered(sqlite_db, 1, answer, at=await setup_inbox())
    agent = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"})
    await rapid.process_event(await lease(1, clarification=True), agent=agent)
    receipt, job = await st.find(repo.RECEIPT, "1"), await st.find(jobs.INPUT, "1")
    assert receipt["decision"] == "pending" and job["answer_attempts"] == 1 and job["due"]


@pytest.mark.asyncio
async def test_clear_answer_does_not_close_a_payment(sqlite_db):
    await _answered(sqlite_db, 1, CLEAR, at=await setup_inbox())
    agent = AsyncMock(return_value={"route": "ask", "reaction": "payment_notice"})
    await rapid.process_event(await lease(1, clarification=True), agent=agent)
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "pending"


STUCK = {"decision": "memory", "review": True, "clarification": True, "answer_unresolved": True,
         "dispatcher_reaction": "needs_owner", "reason": "Ответ получен, но применить его не удалось"}


async def _stuck(sqlite_db, at, ident, answer, **receipt):
    await add(sqlite_db, event(ident, received_at=at))
    await st.put(KIND, str(ident), {"room": office_room(), "event_id": ident, "status": "answered",
                                    "answer": answer, "question": "Что сделать?"})
    await st.put(repo.RECEIPT, str(ident), {**STUCK, **receipt})
    await st.put(jobs.INPUT, str(ident), {"state": "decided", "answer_attempts": 3})


@pytest.fixture
def no_model(monkeypatch):
    decide = AsyncMock(side_effect=AssertionError("model called"))
    monkeypatch.setattr(dispatch, "decide", decide)
    return decide


@pytest.mark.asyncio
async def test_stuck_answers_closed_once_and_guards_kept(sqlite_db, no_model):
    at = await setup_inbox()
    await _stuck(sqlite_db, at, 1, CLEAR)
    await _stuck(sqlite_db, at, 2, UNCLEAR)
    await _stuck(sqlite_db, at, 3, "не без задачи")
    guards = [{"tx_id": 7}, {"owner_action_id": 9}, {"dispatcher_reaction": "to_finance"},
              {"reaction": "finance"}, {"task_id": "linked"}, {"pm_preparing": True}]
    for ident, extra in enumerate(guards, 4):
        await _stuck(sqlite_db, at, ident, CLEAR, **extra)
    linked = 4 + len(guards)
    await _stuck(sqlite_db, at, linked, CLEAR)
    await add(sqlite_db, task(f"vera-inbox-{linked}", status="done"))
    before = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    jobs_before = {r["id"]: r for r in await st.rows(jobs.INPUT)}

    assert await continuity.close_clear_answers() == 0
    closed = await st.find(repo.RECEIPT, "1")
    assert closed["decision"] == "memory" and closed["reason"] == NO_TASK_REASON
    assert not closed["review"] and "answer_unresolved" not in closed
    assert closed["dispatcher_reaction"] == "no_action" and "Veranda" not in str(closed)
    after = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    assert {key: row for key, row in after.items() if key != "1"} == {
        key: row for key, row in before.items() if key != "1"}
    assert {r["id"]: r for r in await st.rows(jobs.INPUT)} == jobs_before

    await continuity.close_clear_answers()
    assert {r["id"]: r for r in await st.rows(repo.RECEIPT)} == after
    no_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_unclear_page_does_not_starve_a_clear_answer(sqlite_db, no_model):
    at = await setup_inbox()
    unclear = continuity.PAGE + 3
    for ident in range(1, unclear + 1):
        await _stuck(sqlite_db, at, ident, UNCLEAR)
    await _stuck(sqlite_db, at, unclear + 1, CLEAR)
    cursor = await continuity.close_clear_answers()
    assert cursor == continuity.PAGE
    assert (await st.find(repo.RECEIPT, str(unclear + 1)))["answer_unresolved"]
    assert await continuity.close_clear_answers(cursor) == 0
    assert (await st.find(repo.RECEIPT, str(unclear + 1)))["decision"] == "memory"
    assert not (await st.find(repo.RECEIPT, str(unclear + 1))).get("answer_unresolved")
    for ident in range(1, unclear + 1):
        assert (await st.find(repo.RECEIPT, str(ident)))["answer_unresolved"]
    no_model.assert_not_awaited()


async def _exhausted(sqlite_db, answer):
    await _answered(sqlite_db, 1, answer, at=await setup_inbox())
    agent, spent = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"}), {}
    for attempt in range(1, rapid.ANSWER_ATTEMPTS + 1):
        await rapid.process_event(await lease(1, clarification=True, rechecks=attempt, **spent), agent=agent)
        spent = {"answer_attempts": (await st.find(jobs.INPUT, "1"))["answer_attempts"]}
    assert (await st.find(repo.RECEIPT, "1"))["answer_unresolved"]


@pytest.mark.asyncio
async def test_owner_closes_an_unclear_answer(sqlite_db, no_model):
    await _exhausted(sqlite_db, UNCLEAR)
    [item] = (await recovery.backlog())["items"]
    assert item["final"] and item["can_close"] and not item["can_retry"]
    assert await recovery.close_without_task(1) == {"closed": True}
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["decision"] == "memory" and receipt["owner_closed"] and not receipt["review"]
    assert "answer_unresolved" not in receipt and receipt["dispatcher_reaction"] == "no_action"
    assert "оплат" not in str(receipt)
    assert not (await recovery.backlog())["items"]
    assert await recovery.close_without_task(1) == {"closed": True}
    assert await st.find(repo.RECEIPT, "1") == receipt
    await continuity.close_clear_answers()
    assert await st.find(repo.RECEIPT, "1") == receipt
    no_model.assert_not_awaited()


@pytest.mark.parametrize("guard", [{"tx_id": 3}, {"reaction": "finance"}, {"owner_action_id": 2},
                                   "card", "busy", "resolved"])
@pytest.mark.asyncio
async def test_owner_close_keeps_protected_inputs(sqlite_db, guard):
    await _exhausted(sqlite_db, UNCLEAR)
    receipt = await st.find(repo.RECEIPT, "1")
    if guard == "card":
        await add(sqlite_db, task("vera-inbox-1", status="done"))
    elif guard == "busy":
        await st.put(jobs.INPUT, "1", {**await st.find(jobs.INPUT, "1"), "fence": "busy"})
    elif guard == "resolved":
        receipt = await st.put(repo.RECEIPT, "1", {**receipt, "answer_unresolved": False})
    else:
        receipt = await st.put(repo.RECEIPT, "1", {**receipt, **guard})
    with pytest.raises(HTTPException):
        await recovery.close_without_task(1)
    assert await st.find(repo.RECEIPT, "1") == receipt
