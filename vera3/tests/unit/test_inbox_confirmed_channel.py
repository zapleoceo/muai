"""An explicit news source is scoped to the broadcasting channel."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add
from test_inbox_question_volume import _message, _ready
from test_inbox_recovery import lease
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import policy, routing_gate
from vera_shared.inbox.clarification import KIND, request_clarification
from vera_shared.inbox.runtime_rapid import rapid

pytestmark = pytest.mark.asyncio


async def test_broadcast_rule_applies_before_the_dispatcher(sqlite_db):
    await _ready()
    event = _message(1, account="fixture")
    event.metadata_.update(is_channel=True, is_group=False, is_supergroup=True)
    await add(sqlite_db, event)
    key = policy.source_identity("telegram", "fixture", event.metadata_)
    await st.put(policy.SOURCE_KIND, key, {"project": "news", "event_id": 1})
    row, = await repo.events(ids=[1])
    assert (await routing_gate.prepare(dict(row)))["reaction"] == "no_action"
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

async def test_owner_reading_instruction_is_reapplied_to_the_verified_channel(sqlite_db):
    await _ready()
    original = _message(1, account="fixture")
    same = _message(2, account="fixture")
    other = _message(3, account="other")
    for item in (original, same, other):
        item.project = "other"
        item.content_text = "Payment received"
        item.metadata_.update(is_channel=True, is_group=False)
    await add(sqlite_db, original, same, other)
    async with sqlite_db() as db:
        assert await request_clarification(db, 1, "К какому проекту относится?")
        # Simulate a reply stored by the earlier version, before channel scope was recognized.
        item = await db.get(Item, (KIND, "1"))
        item.body = {**item.body, "status": "answered",
                     "answer": "Все сообщения этой группы — просто читать и сохранять важные факты."}
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "reaction": "payment_notice"})
    agent = AsyncMock()
    await rapid.process_event(await lease(1, clarification=True, rechecks=3), agent=agent)
    await rapid.process_event(await lease(2), agent=agent)
    agent.assert_not_awaited()
    unknown = AsyncMock(return_value={"route": "memory"})
    await rapid.process_event(await lease(3), agent=unknown)
    unknown.assert_awaited_once()
    for key in ("1", "2"):
        stored = await st.require(repo.RECEIPT, key)
        assert stored["project"] == "news" and stored["decision"] == "memory" and not stored["task_id"]
    assert (await st.require(repo.RECEIPT, "3")).get("project") != "news"
