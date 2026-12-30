"""An accepted broker job survives timeouts, restarts and multi-tool passes."""
import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.financier import (
    agent,
    event_review,
    passes,
    resume,
    review_memory,
    suggestions,
)
from dashboard.console.studio_team import repo
from financier_support import NOW, sql
from test_financier_events import _body, _seed
from test_financier_passes import CTX, _sim
from vera_shared.llm import agent_registry, broker_client, broker_job_calls
from vera_shared.llm.broker_errors import (
    BrokerCallFailed,
    BrokerJobGone,
    BrokerJobPending,
)

pytestmark = pytest.mark.asyncio
DONE = ('{"done":{"summary":"finished"}}', {})


def _ask():
    return agent.broker_ask("chat:fast", "financier")


async def _state(db, key="tx:1"):
    async with db() as s:
        return await repo.get_body(s, resume.KIND, key, lock=False)


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW)
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=None))
    submit = AsyncMock(side_effect=[{"job_id": i} for i in range(51, 61)])
    poll = AsyncMock()
    monkeypatch.setattr(broker_job_calls, "_post", submit)
    monkeypatch.setattr(broker_client, "_poll_job", poll)
    return submit, poll


async def _ledger(db, monkeypatch):
    f7 = await _sim(db, monkeypatch)
    f7.feed.clear()  # объяснение по плану и вопрос рядом не стоят
    await sql(db, "DELETE FROM fin_transactions WHERE id<>1")
    await sql(db, "INSERT INTO inbox_items (source_kind,source_ref,status,reaction,tx_id,steps)"
                  " VALUES ('transaction','1','decided','to_finance',1,'[]')")


async def test_pending_does_not_consume_attempts_and_polls_previous_job(sqlite_db, monkeypatch, broker):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker
    poll.side_effect = [BrokerJobPending(51, 1)] * 4 + [DONE]
    for _ in range(4):
        summary = await passes.daily_pass(CTX, _ask())
        assert (summary["pending"], summary["failed"], summary["inbox"]) == (1, 0, 0)
        assert await review_memory.seen("tx:1") is None and await review_memory.seen("inbox:1") is None
    assert (await _state(sqlite_db))["steps"][0]["id"] == 51
    assert (await passes.daily_pass(CTX, _ask()))["inbox"] == 1
    assert (await review_memory.seen("inbox:1"))["outcome"] == "done"
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"
    assert not await _state(sqlite_db)
    submit.assert_awaited_once()
    assert [c.args[1] for c in poll.await_args_list] == [51] * 5


@pytest.mark.parametrize("reply", [DONE, BrokerJobGone(51)])
async def test_previous_queue_job_is_polled_without_a_replacement(sqlite_db, monkeypatch, broker, reply):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker
    poll.side_effect = [BrokerJobPending(51, 1), reply]
    label, workflow, _ = agent_registry.CATALOG["finance"]
    with monkeypatch.context() as previous:
        previous.setitem(agent_registry.CATALOG, "finance", (label, workflow, "agent.office"))
        assert (await passes.daily_pass(CTX, _ask()))["pending"] == 1
    assert submit.await_args.args[2] == {"queue": "agent.office"}

    summary = await passes.daily_pass(CTX, _ask())
    assert summary["failed"] == int(isinstance(reply, BrokerJobGone))
    assert summary["inbox"] == int(reply == DONE)
    assert not await _state(sqlite_db)
    submit.assert_awaited_once()
    assert [call.args[1] for call in poll.await_args_list] == [51, 51]


async def test_finance_queue_refusal_does_not_submit_to_another_route(sqlite_db, monkeypatch, broker):
    submit, poll = broker
    monkeypatch.setenv("AGENT_QUEUES", "agent.office.finance")
    submit.side_effect = BrokerCallFailed("unknown route queue", status=404,
                                         refusal={"type": "queue_absent", "stage": "before_job"})
    with pytest.raises(BrokerCallFailed, match="unknown route queue"):
        await agent.broker_ask("chat:fast", resume.BACKLOG)(agent.build_messages({"tx_id": 1}))
    submit.assert_awaited_once()
    assert submit.await_args.args[2] == {"queue": "agent.office.finance"}
    assert submit.await_args.args[3]["key_tier"] == "free"
    poll.assert_not_awaited()


async def test_worker_cancelled_after_submission_replays_tool_without_new_mutation(sqlite_db, monkeypatch, broker):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker
    tool = ('{"tool":"owner.ask","args":{"question":"private-question"}}', {})
    poll.side_effect = [tool, asyncio.CancelledError(), tool, DONE]
    with pytest.raises(asyncio.CancelledError):
        await passes.daily_pass(CTX, _ask())
    saved = await _state(sqlite_db)
    assert [s["id"] for s in saved["steps"]] == [51, 52]
    assert all(text not in json.dumps(saved) for text in ("private-question", "messages", "SIM client"))
    monkeypatch.setattr(agent.tools, "call", AsyncMock(side_effect=AssertionError("repeated tool")))
    assert (await passes.daily_pass(CTX, _ask()))["inbox"] == 1
    assert submit.await_count == 2 and await suggestions.count("question") == 0
    assert [c.args[1] for c in poll.await_args_list] == [51, 52, 51, 52]


@pytest.mark.parametrize("change", ["context", "version", "gone"])
async def test_replaces_only_invalid_or_expired_request(sqlite_db, monkeypatch, broker, change):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker
    poll.side_effect = [BrokerJobPending(51, 1)] + ([BrokerJobGone(51)] if change == "gone" else []) + [DONE]
    await passes.daily_pass(CTX, _ask())
    if change == "version":
        await agent_registry.save_prompt("finance", "new instruction", 0)
    elif change == "context":
        await sql(sqlite_db, "UPDATE fin_transactions SET description='changed' WHERE id=1")
    assert (await passes.daily_pass(CTX, _ask()))["inbox"] == 1
    assert submit.await_count == 2
    assert [c.args[1] for c in poll.await_args_list] == ([51, 51, 52] if change == "gone" else [51, 52])


async def test_event_timeout_resumes_without_storing_private_content(sqlite_db, broker):
    await _seed(sqlite_db, project="personal")
    submit, poll = broker
    poll.side_effect = [BrokerJobPending(51, 1), ('{"decision":"include","reason":"verified"}', {})]
    assert await event_review.review_events(CTX, _ask(), 1) == (0, 0)
    assert not await _body(sqlite_db)
    pending = await _state(sqlite_db, "event:81")
    assert pending["steps"][0]["id"] == 51 and "secret" not in json.dumps(pending)
    assert await event_review.review_events(CTX, _ask(), 1) == (1, 0)
    assert (await _body(sqlite_db))["decision"] == "include"
    submit.assert_awaited_once()


async def test_total_wait_is_bounded(sqlite_db, monkeypatch, broker):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker
    poll.side_effect = BrokerJobPending(51, 1)
    monkeypatch.setattr(resume, "utc_naive_now", lambda: NOW)
    await passes.daily_pass(CTX, _ask())
    monkeypatch.setattr(resume, "utc_naive_now", lambda: NOW + timedelta(hours=1))
    assert (await passes.daily_pass(CTX, _ask()))["failed"] == 1
    assert (await _state(sqlite_db))["expired"]
    assert not await resume.pending_transactions()
    assert (await review_memory.seen("tx:1"))["attempts"] == 1
    assert (await passes.daily_pass(CTX, _ask()))["failed"] == 1
    submit.assert_awaited_once()


async def test_changed_registry_while_polling_drops_old_reply(sqlite_db, monkeypatch, broker):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker

    async def changed(*args, **kwargs):
        await agent_registry.save_prompt("finance", "updated", 0)
        return DONE

    poll.side_effect = changed
    first = await passes.daily_pass(CTX, _ask())
    assert (first["pending"], first["cursor"], first["failed"]) == (1, 0, 0)
    assert not await review_memory.seen("tx:1")
    poll.side_effect = [DONE]
    assert (await passes.daily_pass(CTX, _ask()))["inbox"] == 1
    assert submit.await_count == 2


async def test_pending_outside_fresh_window_without_inbox_entry(sqlite_db, monkeypatch, broker):
    await _ledger(sqlite_db, monkeypatch)
    await sql(sqlite_db, "DELETE FROM inbox_items")
    submit, poll = broker
    poll.side_effect = [BrokerJobPending(51, 1), DONE]
    assert (await passes.daily_pass(CTX, _ask()))["pending"] == 1
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW + timedelta(days=3))
    result = await passes.daily_pass(CTX, _ask())
    assert result["pending"] == 0 and result["reviewed"] == 1
    submit.assert_awaited_once()


@pytest.mark.parametrize("late", [DONE, BrokerJobGone(51)])
async def test_final_poll_accepts_ready_job_without_resubmitting(sqlite_db, monkeypatch, broker, late):
    await _ledger(sqlite_db, monkeypatch)
    submit, poll = broker
    poll.side_effect = [BrokerJobPending(51, 1), late]
    monkeypatch.setattr(resume, "utc_naive_now", lambda: NOW)
    assert (await passes.daily_pass(CTX, _ask()))["pending"] == 1
    monkeypatch.setattr(resume, "utc_naive_now", lambda: NOW + timedelta(minutes=35))
    summary = await passes.daily_pass(CTX, _ask())
    assert summary["pending"] == 0
    assert summary["failed"] == int(isinstance(late, BrokerJobGone))
    assert summary["inbox"] == int(late == DONE)
    assert not await _state(sqlite_db)
    assert poll.await_args.kwargs["ceiling"] == 1
    assert [c.args[1] for c in poll.await_args_list] == [51, 51]
    submit.assert_awaited_once()
