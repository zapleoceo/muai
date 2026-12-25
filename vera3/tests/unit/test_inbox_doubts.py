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
from test_inbox_one_triage import card, incoming, one, run, said  # noqa: F401
from test_inbox_recovery import lease
from vera_shared.db.engine import get_session
from vera_shared.inbox.clarification import (
    KIND as QUESTION,
)
from vera_shared.inbox.clarification import (
    answer_clarification,
    request_clarification,
)
from vera_shared.inbox.wake import TRIAGE

UNSURE, SILENT, NO_TEXT = "rule:low_confidence", "rule:second_unavailable", "rule:no_text"
QUIET = {"source": "telegram", "status": "done", "triage": {"needs_action": False}, "nature": None, "importance": 10,
         "content": "ок", "meta": {}}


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
    result = doubts.settle(unsure, QUIET, first(reaction), first("no_action"))
    if route is None:
        assert result is unsure
    else:
        assert result["route"] == route and result["low_confidence"] and result["save"] and not result["review"]
        assert result["outcome"].startswith("не уверен") and result["_dispatcher"]["reaction"] == "no_action"


def test_a_sure_model_and_an_answer_of_the_owner_stay_as_they_are():
    sure = said("needs_owner")
    calm = first("no_action")
    assert doubts.settle(sure, QUIET, calm, calm) is sure
    for project in ("personal", "itstep"):
        unsure = said(by=UNSURE, project=project)
        assert doubts.settle(unsure, {**QUIET, "owner_answer": "сделай"}, calm, calm, confirmed=True) is unsure
        assert doubts.settle(unsure, QUIET, None) is unsure


@pytest.mark.parametrize("second", ["assign", "to_finance", "security_alert", "needs_owner", None])
def test_the_stronger_model_is_heard(second):
    unsure = said(by=UNSURE)
    result = doubts.settle(unsure, QUIET, first("no_action"), first(second) if second else None)
    assert result["review"] and result["route"] == unsure["route"] and "low_confidence" not in result
    assert (result.get("question") == doubts.THREAT) == (second == "security_alert")


@pytest.mark.parametrize("over", [
    {"importance": 65}, {"content": "Счёт на 300 $"}, {"content": "Нужно решить до 5 августа"},
    {"content": "Ваш пароль изменён"}, {"triage": {"needs_action": False, "topics": ["Финансы"]}},
    {"triage": {"needs_action": False, "topics": ["здоровье"]}}, {"triage": {}}, {"status": "error"},
    {"triage": {"needs_action": False, "signals": [{"type": "event", "date": "2026-12-30"}]}},
    {"triage": {"needs_action": False, "signals": [{"type": "decision"}]}}])
def test_money_dates_threats_and_people_are_never_closed_on_a_doubt(over):
    unsure, calm = said(by=UNSURE), first("no_action")
    assert doubts.settle(unsure, {**QUIET, **over}, calm, calm) is unsure


@pytest.mark.parametrize("status", ["pending", "processing"])
def test_a_quiet_doubt_waits_for_the_first_triage(status):
    calm = first("no_action")
    result = doubts.settle(said(by=UNSURE), {**QUIET, "status": status, "triage": {}}, calm, calm)
    assert (result["route"], result["reaction"], result["review"]) == ("fallback", TRIAGE, False)
    assert result["triage_waits"] == 1
    unsure = said(by=UNSURE)
    assert doubts.settle(unsure, {**QUIET, "status": status}, calm, calm, waits=doubts.TRIAGE_WAITS) is unsure
    assert result["_dispatcher"]["reaction"] is None and "low_confidence" not in result


@pytest.mark.parametrize("reaction,second,kept", [
    ("assign", None, "assign"), ("security_alert", None, None), ("no_action", "security_alert", None)])
def test_confirmed_it_step_is_shown_without_a_question_or_an_alarm(reaction, second, kept):
    unsure = said(by=UNSURE, project="itstep")
    models = first(reaction), first(second) if second else None
    result = doubts.settle(unsure, QUIET, *models, confirmed=True)
    assert result["route"] == "work" and not result["review"] and result["low_confidence"]
    assert result["_dispatcher"]["reaction"] == kept and not handover.is_alarm(result)
    assert doubts.settle(unsure, QUIET, *models) is unsure  # a guessed project closes nothing


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "pending"])
async def test_a_triage_that_changed_meanwhile_reopens_a_quiet_doubt(sqlite_db, one, status):
    await incoming(sqlite_db, status=status)  # an explicit request, the models saw the row before it was found
    calm = first("no_action")
    receipt = await run(doubts.settle(said(by=UNSURE), QUIET, calm, calm))
    job = await st.find(jobs.INPUT, "1")
    assert "low_confidence" not in receipt
    if status == "done":
        assert receipt["decision"] == "action" and receipt["handover"] == handover.OWNER
    else:
        assert receipt["decision"] == "pending" and receipt["reaction"] == TRIAGE and job["due"]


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
    await incoming(sqlite_db, action=False, importance=10)
    receipt = await run(doubts.settle(said(by=UNSURE), QUIET, first("no_action"), first("spam")))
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
