"""Ordinary messages of a business project never become personal finance work. Synthetic data only."""
import json
from unittest.mock import AsyncMock

import pytest
from dashboard.console.financier import deps_io, event_queue, event_review
from dashboard.console.inbox import dispatch, finance_reports, handover, rapid, repo
from dashboard.console.studio_team import state as st
from server_dispatcher.rules import by_rule
from test_financier_events import CTX, _seed
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from test_server_dispatcher_core import T0, item
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.inbox import business
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.policy import EVENT_KIND, SOURCE_KIND, ProjectChoice
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CHAT = {"chat_id": -903, "chat_type": "chat"}
ANOMALY = {"needs_action": True, "signals": [{"type": "anomaly"}]}


@pytest.fixture
def one(monkeypatch):
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    monkeypatch.setenv("INBOX_STORE", "kv")


async def bind(db, project="veranda"):
    async with db() as s:
        s.add(ProjectMembershipRow(project=project, kind="chat", key="903", source="test"))


async def decide_fast(db, **over):
    await configure()
    triage = over.pop("triage", None)
    row = event(1, meta=CHAT, received_at=utc_naive_now(), **over)
    if triage:
        row.triage_metadata = triage
    await add(db, row)
    verdict = {"route": "finance", "review": False, "save": True, "_dispatcher": {
        "item_id": 1, "by": "queue:agent.office@1/1", "confidence": 0.9, "reaction": "to_finance",
        "attempts": [], "served_model": None}}
    await rapid.process_event(await lease(1), agent=AsyncMock(return_value=verdict))
    return await st.find(repo.RECEIPT, "1")


async def test_report_is_saved_in_the_project(sqlite_db, one):
    await bind(sqlite_db)
    receipt = await decide_fast(sqlite_db, project="other")
    assert (receipt["decision"], receipt["project"], receipt["project_rule"]) == ("memory", "veranda", business.RULE)
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["reason"] == business.REASON
    assert receipt["reaction"] == "memory" and not receipt["task_id"] and not await st.find(QUESTION, "1")
    async with sqlite_db() as db:
        assert (await db.get(EventRow, 1)).project == "veranda"


@pytest.mark.parametrize("bound,over", [
    ("veranda", {"nature": "my_intent"}),
    ("personal", {}),
    (None, {"project": "veranda"}),  # only a guess of the triage
    (None, {"project": "other"}),
])
async def test_other_messages_still_go_to_finance(sqlite_db, one, bound, over):
    if bound:
        await bind(sqlite_db, bound)
    receipt = await decide_fast(sqlite_db, **over)
    assert receipt["dispatcher_reaction"] == "to_finance" and receipt["reaction"] == "finance"
    assert "project_rule" not in receipt


async def test_reported_problem_reaches_people(sqlite_db, one):
    await bind(sqlite_db)
    receipt = await decide_fast(sqlite_db, triage=ANOMALY)
    assert receipt["handover"] == handover.OWNER and receipt["task_id"] == "vera-inbox-1"
    assert "project_rule" not in receipt


@pytest.mark.parametrize("triage,saved", [(None, True), (ANOMALY, False)])
async def test_batch_triage_follows_the_same_rule(sqlite_db, monkeypatch, triage, saved):
    await bind(sqlite_db)
    row = event(1, meta=CHAT, project="other")
    if triage:
        row.triage_metadata = triage
    await add(sqlite_db, row)
    reply = json.dumps({"items": [{"id": 1, "action": "to_finance", "confidence": 0.97}]})
    monkeypatch.setattr(dispatch, "chat_async", AsyncMock(return_value=(reply, {})))
    await dispatch.process(await repo.events())
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["decision"] == "memory" and receipt.get("dispatcher_reaction") != "to_finance"
    assert (receipt.get("project_rule") == business.RULE) is saved
    assert bool(await st.find(QUESTION, "1")) is not saved
    async with sqlite_db() as db:
        assert not saved or (await db.get(EventRow, 1)).project == "veranda"


async def test_financier_does_not_take_reports(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db, meta=CHAT)
    assert await deps_io.inbox_count() == 1  # the project is only a guess
    await bind(sqlite_db)
    ask = AsyncMock()
    assert await event_review.review_events(CTX, ask, 2) == (0, 0)
    ask.assert_not_awaited()
    assert await event_review.handover(81) is None and await deps_io.inbox_count() == 0
    assert not await st.find(event_queue.KIND, "81") and not await st.find(QUESTION, "81")


async def test_financier_keeps_evidence_of_an_operation(sqlite_db):
    await _seed(sqlite_db, meta=CHAT, tx_id=5)
    await bind(sqlite_db)
    async with sqlite_db() as db:
        assert [row["tx_id"] for row in await event_queue.handoffs(db, ids=[81])] == [5]
        assert await event_queue.reports(db, ids=[81]) == {}


async def test_bank_operations_keep_their_rule():
    assert by_rule(item(source_kind="transaction"), T0).reaction == "to_finance"


@pytest.mark.parametrize("change,evidence,expected", [
    ({}, "chat:veranda", True),
    ({"owner_answer": "Учесть как расход"}, "chat:veranda", False),
    ({"owner_answer": "Учесть как расход"}, EVENT_KIND, False),  # an earlier answer named the project
    ({"owner_answer": "Веранда"}, EVENT_KIND, True),  # the answer only names the project
    ({"owner_answer": "100"}, EVENT_KIND, False),
    ({"meta": {"author_role": "self"}}, SOURCE_KIND, False),
    ({"meta": {"direction": "sent"}}, SOURCE_KIND, False),
    ({"source": "voice_command"}, SOURCE_KIND, False),
    ({"triage": ANOMALY}, SOURCE_KIND, False),
])
async def test_what_counts_as_a_report(change, evidence, expected):
    choice = ProjectChoice("veranda", "verified", None, [evidence])
    assert business.is_report({"source": "telegram", **change}, choice) is expected


async def open_question(db):
    await _seed(db, meta=CHAT)
    ask = AsyncMock(return_value=('{"decision":"clarify","reason":"Какую сумму учесть?"}', {}))
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    await st.put(repo.RECEIPT, "81", {"decision": "memory", "reaction": "finance", "project": "veranda",
                                      "dispatcher_reaction": "to_finance"})
    assert (await st.find(QUESTION, "81"))["status"] == "open"


async def test_open_question_closes_itself_once(sqlite_db):
    await open_question(sqlite_db)
    await finance_reports.close_reports()
    assert (await st.find(QUESTION, "81"))["status"] == "open"  # the project is not confirmed
    await bind(sqlite_db)
    await finance_reports.close_reports()
    question, receipt = await st.find(QUESTION, "81"), await st.find(repo.RECEIPT, "81")
    assert (question["status"], question["closed_by"]) == ("resolved", business.RULE)
    assert "answer" not in question and "answered_at" not in question
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["reason"] == business.REASON
    await finance_reports.close_reports()
    assert await st.find(QUESTION, "81") == question and await st.find(repo.RECEIPT, "81") == receipt


@pytest.mark.parametrize("change", [{"question": "Согласовать дату?"}, {"status": "answered", "answer": "Учесть"}])
async def test_other_questions_are_left_alone(sqlite_db, change):
    await open_question(sqlite_db)
    await bind(sqlite_db)
    body = await st.put(QUESTION, "81", {**await st.find(QUESTION, "81"), **change})
    await finance_reports.close_reports()
    assert await st.find(QUESTION, "81") == body
