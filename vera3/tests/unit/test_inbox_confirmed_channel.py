"""An explicit news source is scoped to the broadcasting channel."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import dispatch, rapid, repo, routing_gate
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add
from test_inbox_question_volume import _message, _ready
from test_inbox_recovery import lease
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import KIND

pytestmark = pytest.mark.asyncio


async def test_broadcast_rule_applies_before_both_dispatchers(sqlite_db):
    await _ready()
    event = _message(1, account="fixture")
    event.metadata_.update(is_channel=True, is_group=False, is_supergroup=True)
    await add(sqlite_db, event)
    key = policy.source_identity("telegram", "fixture", event.metadata_)
    await st.put(policy.SOURCE_KIND, key, {"project": "news", "event_id": 1})
    row, = await repo.events(ids=[1])
    assert (await dispatch.decide([row]))[1]["reaction"] == "no_action"
    assert not await routing_gate.prepare(dict(row), automatic=False)
    assert not await routing_gate.prepare({**row, "meta": {**row["meta"], "is_group": True}})
    assert not await routing_gate.prepare({**row, "triage": {"signals": [{"type": "anomaly"}]}})
    assert not await routing_gate.prepare({**row, "nature": "my_intent"})
    assert not await routing_gate.prepare({**row, "owner_answer": "Проверить"})
    other = await routing_gate.prepare({**row, "account": "separate"})
    assert other["review"] and other["question"] == policy.QUESTION
    agent = AsyncMock()
    await rapid.process_event(await lease(1), agent=agent)
    agent.assert_not_awaited()
    assert not await st.find(KIND, "1")
    receipt = await st.find("inbox_receipt", "1")
    assert receipt["decision"] == "memory" and receipt["project"] == "news"
    assert not receipt.get("task_id") and not receipt.get("review")
