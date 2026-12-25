"""Registry keys locate only the editable portion of the actual dashboard model requests."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dashboard.console import office_pm, pm_brief
from dashboard.console.financier import agent, event_review
from dashboard.console.inbox import dispatch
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
    monkeypatch.setattr(event_review, "owner_answer", AsyncMock(return_value=None))
    event = {"event_id": 1, "source": "telegram", "project": "personal", "tx_id": None,
             "money": [{"event_id": 1, "amount": 10, "currency": "USD"}]}
    await event_review._decide(event, SimpleNamespace(allowed=True, prompt="event-policy"), None, ask)
    system, data = _context(broker, "finance")
    assert "event-policy" in system and "clarify" in system
    assert json.loads(data)["money"][0]["currency"] == "USD"


async def test_pm_keeps_scope_and_brief_format(sqlite_db, monkeypatch):
    broker = AsyncMock(return_value=(json.dumps(dict.fromkeys(pm_brief.FIELDS, "Check it")), {}))
    monkeypatch.setattr(office_pm, "chat_async_via_broker", broker)
    row = {"project": "vera", "title": "test", "goal": "check", "event_id": 51, "trusted": False}
    row.update(broker_context=[], broker_job=None, broker_key="test-pm", prompt_version="v1")
    await office_pm._prepare(row, "pm-policy")
    system, data = _context(broker, "pm")
    assert "pm-policy" in system and terms(owner=False) in system
    assert all(key in system for key in pm_brief.FIELDS)
    assert not json.loads(data)["trusted"]


async def test_legacy_dispatcher_keeps_dynamic_context(monkeypatch):
    mock = AsyncMock(return_value=('{"items":[{"id":5,"action":"noise"}]}', {}))
    monkeypatch.setattr(dispatch, "chat_async", mock)
    monkeypatch.setattr(dispatch.repo, "available", AsyncMock(return_value=["dot"]))
    monkeypatch.setattr(dispatch, "owner_rules", AsyncMock(return_value="owner-policy"))
    monkeypatch.setattr(dispatch.context, "packet", AsyncMock(return_value=({"inputs": [{"id": 5}]}, {})))
    monkeypatch.setattr(dispatch.gate, "stamped", AsyncMock(return_value={}))
    row = {"id": 5, "source": "telegram", "_project_choice": SimpleNamespace(project="personal"),
           "_policy": SimpleNamespace(prompt="dispatch-policy"), "owner_answer": "supplement"}
    await dispatch.decide([row])
    system, data = _context(mock, "legacy-dispatcher")
    assert all(text in system for text in ("owner-policy", "dispatch-policy", "dot", "confidence"))
    assert json.loads(data)["inputs"][0]["owner_answer"] == "supplement"
