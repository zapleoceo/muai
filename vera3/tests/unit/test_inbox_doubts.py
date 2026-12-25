"""Nobody was sure: the machinery waits, the reversible is applied with a mark, the owner is not asked."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import (
    doubts,
    handover,
    jobs,
    limits,
    mark_read_gate,
    rapid,
    repo,
)
from dashboard.console.studio_team import state as st
from test_inbox_one_triage import card, incoming, run, said
from test_inbox_recovery import lease
from vera_shared.db.engine import get_session
from vera_shared.inbox.clarification import (
    KIND as QUESTION,
)
from vera_shared.inbox.clarification import (
    answer_clarification,
    request_clarification,
)

UNSURE, SILENT, NO_TEXT = "rule:low_confidence", "rule:second_unavailable", "rule:no_text"
QUIET = {"source": "telegram", "triage": {}, "nature": None, "importance": 10, "content": "ок", "meta": {}}


def first(reaction, reason="обычный разговор"):
    return SimpleNamespace(reaction=reaction, reason=reason)


@pytest.mark.parametrize("by,fallback,again", [
    (SILENT, False, True), (SILENT, True, True), (UNSURE, False, False), (UNSURE, True, True),
    (NO_TEXT, True, True), (NO_TEXT, False, False)])
def test_a_doubt_is_asked_again_twice_and_only_with_somebody_to_ask(by, fallback, again):
    doubt = said(by=by)
    for spent in range(doubts.DOUBT_RECHECKS):
        result = doubts.recheck({"doubts": spent}, doubt, fallback=fallback)
        assert (result is not doubt) == again
        if again:
            assert result["route"] == "fallback" and result["doubts"] == spent + 1 and not result["review"]
    assert doubts.recheck({"doubts": doubts.DOUBT_RECHECKS}, doubt, fallback=fallback) is doubt


@pytest.mark.parametrize("by", ["rule:model_unavailable", "rule:context_unavailable"])
def test_an_outage_has_no_separate_count(by):
    result = doubts.recheck({"doubts": 9}, said(by=by), fallback=False)
    assert result["route"] == "fallback" and "doubts" not in result


@pytest.mark.parametrize("reaction,route", [
    ("no_action", "memory"), ("spam", "memory"), ("assign", None), ("reply_needed", None),
    ("to_finance", None), ("security_alert", None), ("needs_owner", None)])
def test_only_the_reversible_is_applied(reaction, route):
    unsure = said(by=UNSURE)
    result = doubts.settle(unsure, QUIET, first(reaction))
    if route is None:
        assert result is unsure
    else:
        assert result["route"] == route and result["low_confidence"] and result["save"] and not result["review"]
        assert result["outcome"].startswith("не уверен") and result["_dispatcher"]["reaction"] == "no_action"


def test_a_sure_model_and_an_answer_of_the_owner_stay_as_they_are():
    sure = said("needs_owner")
    assert doubts.settle(sure, QUIET, first("no_action")) is sure
    unsure = said(by=UNSURE)
    assert doubts.settle(unsure, {**QUIET, "owner_answer": "сделай"}, first("no_action")) is unsure
    assert doubts.settle(unsure, QUIET, None) is unsure


def test_it_step_is_shown_without_a_question():
    result = doubts.settle(said(by=UNSURE, project="itstep"), QUIET, first("assign"))
    assert result["route"] == "work" and not result["review"] and result["low_confidence"]


@pytest.mark.asyncio
async def test_silent_second_model_waits_then_goes_to_the_coordinators(sqlite_db):
    await incoming(sqlite_db)
    ticket = {}
    for spent in range(1, doubts.DOUBT_RECHECKS + 1):
        receipt = await run(said(by=SILENT), **ticket)
        job = await st.find(jobs.INPUT, "1")
        assert receipt["decision"] == "pending" and job["due"] and job["doubts"] == spent
        assert await card() is None and not await st.find(QUESTION, "1")
        ticket = {key: job[key] for key in ("doubts", "rechecks")}
    receipt = await run(said(by=SILENT), **ticket)
    assert receipt["decision"] == "action" and receipt["handover"] == handover.OWNER
    assert await card() is not None and not await st.find(QUESTION, "1")


@pytest.mark.asyncio
async def test_an_unsure_quiet_input_is_marked_and_stays_unread(sqlite_db):
    await incoming(sqlite_db, action=False)
    receipt = await run(doubts.settle(said(by=UNSURE), QUIET, first("no_action")))
    assert receipt["decision"] == "memory" and receipt["low_confidence"] and "не уверен" in receipt["reason"]
    assert "low_confidence" in mark_read_gate.OPEN
    assert await card() is None and not await st.find(QUESTION, "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("error,counted", [(ValueError("текст"), True), (TimeoutError(), False)])
async def test_an_exception_never_decides(sqlite_db, error, counted):
    # The input is an explicit task: earlier such a failure became an internal check without any judgement.
    await incoming(sqlite_db)
    await rapid.process_event(await lease(1), agent=AsyncMock(side_effect=error))
    job, receipt = await st.find(jobs.INPUT, "1"), await st.find(repo.RECEIPT, "1")
    assert receipt["decision"] == "pending" and job["due"] and await card() is None
    assert bool(job.get("failures")) == counted
    if counted:
        assert job["error"] == "ValueError" and "текст" not in str(job)
        await rapid.process_event(await lease(1, rechecks=9, failures=limits.FAULTS - 1), agent=AsyncMock(side_effect=error))
        job = await st.find(jobs.INPUT, "1")
        assert job["state"] == "failed" and not job.get("due") and "ValueError" in job["failed_why"]


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["personal", "itstep"])
async def test_an_unusable_answer_gets_a_card_from_the_system(sqlite_db, project):
    from dashboard.console.inbox import continuity
    from test_inbox_continuity import setup_inbox
    from test_inbox_dispatch import add, event

    await add(sqlite_db, event(1, received_at=await setup_inbox()))
    async with get_session() as db:
        await request_clarification(db, 1, "Проект?")
    async with get_session() as db:
        await answer_clarification(db, 1, "сделайте как в прошлый раз")
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "review": True, "project": project,
                                     "dispatcher_reaction": "needs_owner"})
    await st.put(jobs.INPUT, "1", {"state": "existing", "clarification": True, "answer_repaired": True})
    await continuity.restore_pending()
    receipt = await st.find(repo.RECEIPT, "1")
    if project == "itstep":
        assert receipt["answer_unresolved"] and "вручную" not in receipt["reason"] and await card() is None
        return
    task = await card()
    assert receipt["decision"] == "action" and receipt["task_id"] == task.task_id and not receipt["review"]
    assert "Владелец уже ответил" in task.next_action and "в прошлый раз" not in task.next_action
    assert (await st.find(QUESTION, "1"))["status"] == "answered"
    await continuity.restore_pending()
    assert await st.find(repo.RECEIPT, "1") == receipt
