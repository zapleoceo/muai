"""Registry keys locate only the editable portion of the actual dashboard model requests."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dashboard.console import office_pm, pm_brief
from dashboard.console.financier import agent, event_review
from office_pm_helpers import pm_turn, subscription
from vera_shared.llm.templates_dashboard import TEMPLATES
from vera_shared.office.request_terms import terms

pytestmark = pytest.mark.asyncio


def _context(mock, name):
    request = mock.await_args.kwargs
    assert request["agent"] == name
    system, data = request["messages"]
    assert system["role"] == "system" and data["role"] == "user"
    template = TEMPLATES[name]
    assert system["content"].count(template) == 1
    assert template not in data["content"]
    return system["content"].replace(template, "edited"), data["content"]


@pytest.mark.parametrize("fallback", [True, False])
async def test_finance_both_protocols(monkeypatch, fallback):
    if fallback:
        monkeypatch.setattr(agent.deps, "prompt_runtime", lambda: None)
    broker = AsyncMock(return_value=('{"decision":"include","reason":"verified"}', {}))
    monkeypatch.setattr(agent, "chat_async_via_broker", broker)
    ask = agent.broker_ask("chat:fast", "financier")
    await ask(agent.build_messages({"task": "check-ledger"}, rules="ledger-policy"))
    system, data = _context(broker, "finance")
    assert "ledger-policy" in system and "check-ledger" in data and "suggest.plan_paid" in system
    monkeypatch.setattr(event_review, "read_answer", AsyncMock(return_value={}))
    event = {"event_id": 1, "source": "telegram", "project": "personal", "tx_id": None,
             "money": [{"event_id": 1, "amount": 10, "currency": "USD"}]}
    await event_review._decide(event, SimpleNamespace(allowed=True, prompt="event-policy"), None, ask)
    system, data = _context(broker, "finance")
    assert "event-policy" in system and "clarify" in system
    assert json.loads(data)["money"][0]["currency"] == "USD"


async def test_pm_keeps_scope_and_brief_format(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch)
    office_pm._policy.return_value.prompt = "pm-policy"
    await office_pm.enqueue(task_id="test-pm", project="vera", title="test", goal="check", event_id=51)
    await pm_turn()
    system, data = _context(broker, "pm")
    assert system.index("Верни объект JSON") < system.index("pm-policy") and terms(owner=False) in system
    assert all(key in system for key in pm_brief.FIELDS)
    assert "обязательные критерии владельца и требуемую приёмку" in system
    assert "пассивное наблюдение" in system and "владелец явно перенёс на прод" in system
    assert not json.loads(data)["trusted"]
