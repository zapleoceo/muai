"""No external services or private data. Exercises the live decision and persisted owner feedback."""
import json
from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.studio_team import state
from test_server_dispatcher_core import T0, Clock, FakeQueue, item, ok_result, ports
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.inbox.dispatch_core.decide import decide
from vera_shared.inbox.dispatch_core.decide_row import _route
from vera_shared.inbox.policy import (
    AGENT_RULES_KIND,
    QUESTION,
    confidence_threshold,
    load_policy,
    record_answer,
    resolve_project,
)

pytestmark = pytest.mark.asyncio
URL = "/console/api/inbox/rules"


async def test_editor_updates_only_selected_scope(sqlite_db):
    async with client(console_app()) as owner:
        for doc in [{"agent": "Dispatcher", "text": "Запрашивать срок"},
                    {"project": "SIM", "text": "Проверять источник"},
                    {"agent": "finance", "text": "Финансовое правило"},
                    {"text": "Общее правило"}]:
            assert (await owner.put(URL, json=doc)).status_code == 200
        assert (await owner.get(URL + "?agent=DISPATCHER")).json() == {
            "agent": "dispatcher", "text": "Запрашивать срок"}
        for doc in ({"project": "sim", "agent": "finance"}, {"agent": []}, {"agent": " "}, {"agent": "bad!"}):
            assert (await owner.put(URL, json={**doc, "text": "x"})).status_code == 422
        scope = await load_policy("sim", "dispatcher")
        assert scope.allowed and "Проверять источник" in scope.prompt
        assert "Запрашивать срок" in scope.prompt and "Общее правило" in scope.prompt
        assert "Финансовое правило" not in scope.prompt
        assert "Запрашивать" not in str(scope.receipt)
        await owner.put(URL, json={"agent": "dispatcher", "text": "Вторая версия"})
        updated = await load_policy("SIM", "dispatcher")
        assert updated.receipt["agent_version"] != scope.receipt["agent_version"]
        assert updated.receipt["project_version"] == scope.receipt["project_version"]
        await owner.post(URL + "/revert", json={"agent": "dispatcher"})
        assert (await load_policy("sim", "dispatcher")).receipt == scope.receipt
    assert not (await load_policy("other", "dispatcher")).allowed
    assert not (await load_policy("vera", "")).allowed
    assert "Офисе" in (await load_policy("itstep", "pm")).prompt
    await state.put("policy", "staff-x", {"rules": "Специалист"})
    assert "Специалист" in (await load_policy("vera", "staff-x")).prompt


async def test_explicit_source_and_ambiguous_signals(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    row = {"source": "gmail", "meta": {"to": "Payments+1@example.invalid"}, "project": "personal"}
    choice = await resolve_project(row)
    assert choice.project == "veranda" and choice.evidence == ["connector"]
    assert (await resolve_project({**row, "account": "x@itstep.org"})).reason == "project_conflict"
    technical = {"project": "personal", "content": "См. https://example.invalid/#task:main:vera-inbox-100"}
    assert (await resolve_project(technical)).project == "personal"
    assert (await resolve_project({"content": "SIM и Vera"})).question == QUESTION
    assert (await resolve_project({"content": "SIM", "project": "personal"})).question == QUESTION
    assert (await resolve_project({"content": "SIM"})).project == "sim"
    assert (await resolve_project({"project": "unknown"})).reason == "unknown_project"
    assert (await resolve_project({"meta": {"chat_title": "Веранда"}})).project == "veranda"
    async with sqlite_db() as db:
        db.add(ProjectMembershipRow(project="itstep", kind="chat", key="42", source="folder"))
    assert (await resolve_project({"source": "telegram", "meta": {"chat_id": -42}})).project == "itstep"


@pytest.mark.parametrize("source,meta", [
    ("telegram", {"chat_id": 441}),
    ("gmail", {"from": "source@example.invalid"}),
])
async def test_owner_feedback_is_scoped_and_idempotent(sqlite_db, source, meta):
    row = {"id": 123, "source": source, "meta": meta, "account": "test"}
    async with sqlite_db() as db:
        db.add(EventRow(id=123, source=source, source_event_id="xyz", account="test", metadata_=meta, occurred_at=T0))
        await db.flush()
        assert await record_answer(db, 123, None, "Разово проект SIM", QUESTION) == "sim"
        assert (await resolve_project(row, db)).project == "sim"
        assert (await resolve_project({**row, "id": 124}, db)).question
        for _ in range(2):
            assert await record_answer(db, 123, None, "Запомни: проект Веранда", QUESTION) == "veranda"
        assert await record_answer(db, 123, None, "Не запоминай проект SIM", QUESTION) is None
    assert (await resolve_project({**row, "id": 124})).project == "veranda"
    assert (await resolve_project({**row, "id": 124, "account": "different"})).question
    async with sqlite_db() as db:
        await record_answer(db, 123, None, "SIM", QUESTION)
    assert (await resolve_project(row)).project == "sim"
    assert (await resolve_project({**row, "id": 124})).project == "veranda"


async def test_before_action_including_renewed_budget(sqlite_db, monkeypatch):
    monkeypatch.setenv("DISPATCHER_MIN_CONFIDENCE", "nan")
    assert confidence_threshold() == .7
    monkeypatch.setenv("DISPATCHER_MIN_CONFIDENCE", "0.8")
    await state.put(AGENT_RULES_KIND, "dispatcher", {"text": "Проверять исполнителя"})
    await state.put("inbox_project_rules", "sim", {"text": "Проверять проект"})
    queue = FakeQueue(ok_result())
    runtime = ports(queue, Clock(T0 + timedelta(minutes=4)))
    unknown = await decide(item(task_id="linked"), runtime, idem_prefix="live", live=True)
    assert _route(unknown)["question"] == QUESTION and not queue.calls
    for confidence in (0, .79, None, True, "Infinity", "1", 4, .8):
        queue.result = ok_result(json.dumps({"reaction": "assign", "confidence": confidence}))
        result = await decide(item(), runtime, idem_prefix="live", live=True, project="sim",
                              renew_budget=True, owner_answer="Однократно")
        routed = _route(result)
        assert result.decision_ms == 240000
        assert routed["policy"]["agent"] == "dispatcher"
        assert routed["review"] is (confidence != .8)
        if confidence != .8:
            assert routed["question"] and routed["route"] == "memory"
        else:
            assert routed["route"] == "ops"
        messages = queue.calls[-1][0]
        assert "Проверять исполнителя" in messages[0]["content"] and "Проверять проект" in messages[0]["content"]
        assert "Однократно" in messages[1]["content"] and "Однократно" not in messages[0]["content"]
    queue.result = ok_result(json.dumps({"reaction": "assign", "confidence": 1, "project": "vera"}))
    conflict = await decide(item(), runtime, idem_prefix="live", live=True, project="sim", renew_budget=True)
    assert _route(conflict)["question"] == QUESTION
    assert conflict.decided_by == "rule:project_conflict"


async def test_live_rules_cover_shortcuts_and_assignment(sqlite_db):
    await state.put(AGENT_RULES_KIND, "dispatcher", {"text": "Проверять условия"})
    await state.put("inbox_project_rules", "vera", {"text": "Не раскрывать сообщения"})
    expected = await load_policy("vera", "dispatcher")
    queue = FakeQueue(ok_result())
    runtime = ports(queue, Clock(T0))
    for shortcut in (item(task_id="existing"), item(kind="notification"), item(source_kind="transaction")):
        result = await decide(shortcut, runtime, idem_prefix="live", live=True, project="vera")
        assert _route(result)["policy"] == expected.receipt
        steps = [step["step"] for step in result.steps]
        assert steps.index("policy") < steps.index("rule")
    assert not queue.calls
    for title, brief in (("Проверить сроки", "Проверить сроки"), ("Ссылка https://example.invalid", "")):
        queue.result = ok_result(json.dumps({"reaction": "assign", "confidence": .95,
                                            "task": {"title": title, "type": "finance"}}))
        result = await decide(item(), runtime, idem_prefix="live", live=True, project="vera")
        routed = _route(result)
        assert routed["_dispatcher"]["reaction"] == "assign" and routed["route"] == "finance"
        assert routed["brief"] == brief and routed["policy"] == expected.receipt


@pytest.mark.parametrize("name", ["muai", "Vera", "вера"])
async def test_the_rules_say_that_vera_and_muai_are_one_project(sqlite_db, name):
    prompt = (await load_policy(name, "pm")).prompt
    assert "Правила проекта vera (имена vera, muai, вера означают один и тот же проект):" in prompt
    assert "один и тот же" not in (await load_policy("sim", "pm")).prompt
