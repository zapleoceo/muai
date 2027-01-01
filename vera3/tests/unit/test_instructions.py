"""One table of instructions: rules by key, the memo of a chat, a new kind of key. All chats and texts are invented."""
from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from brain_triage import triage_calls
from brain_triage.saved_rules import saved_rules
from console_kit import client, console_app
from dashboard.console.studio_team import state
from test_server_dispatcher_core import T0, Clock, FakeQueue, item, ok_result, ports
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.inbox import instructions, routing_gate
from vera_shared.inbox.dispatch_core.decide import decide
from vera_shared.inbox.instructions import (
    AGENT_RULES_KIND,
    CHAT_RULES_KIND,
    Kind,
    collect,
    titled,
)
from vera_shared.inbox.policy import load_policy
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND

pytestmark = pytest.mark.asyncio
URL = "/console/api/inbox/rules"
MEMO = "Отчёты этого чата сохраняй без задачи."
HERE = {"source": "telegram", "meta": {"chat_id": -1000000000042}}
OTHER = {"source": "telegram", "meta": {"chat_id": 43}}


def _event(ident: int, source: str = "telegram", **meta) -> EventRow:
    return EventRow(id=ident, source=source, account="box", content_text=f"текст {ident}",
                    occurred_at=datetime(2026, 12, 1, 9), metadata_=meta)


async def _bind(db_session, project: str = "vera", key: str = "42") -> None:
    async with db_session() as db:
        db.add(ProjectMembershipRow(project=project, kind="chat", key=key, label="Отчёты", source="folder"))


async def test_rules_come_only_by_the_keys_of_the_task(sqlite_db):
    await state.put(PROJECT_RULES_KIND, "vera", {"text": "правило проекта"})
    await state.put(PROJECT_RULES_KIND, "sim", {"text": "чужой проект"})
    await state.put(AGENT_RULES_KIND, "dispatcher", {"text": "правило роли"})
    await state.put("policy", "dispatcher", {"rules": "настройка сотрудника"})
    await state.put("inbox", "rules", {"text": "общее правило"})
    await state.put(CHAT_RULES_KIND, "42", {"text": MEMO})
    await state.put(CHAT_RULES_KIND, "43", {"text": "  "})
    found = await collect({"project": "vera", "agent": "dispatcher", "event": HERE})
    assert [rule.text for rule in found] == [
        "правило проекта", "общее правило", "настройка сотрудника", "правило роли", MEMO]
    assert [rule.text for rule in await collect({"project": "vera", "agent": "pm"})] == ["правило проекта"]
    assert await collect({"event": OTHER}) == []


@pytest.mark.parametrize("facts", [
    {}, {"event": None}, {"event": {"source": "gmail", "meta": {"chat_id": 42}}},
    {"event": {"source": "telegram", "meta": None}}, {"event": {"source": "telegram", "meta": {"chat_id": "x"}}}])
async def test_without_keys_there_are_no_rules_and_no_query(monkeypatch, facts):
    def _database():
        raise AssertionError("the database is not needed")
    monkeypatch.setattr(instructions, "get_session", _database)
    assert await collect(facts) == [] and titled([]) == ""


async def test_the_memo_reaches_the_dispatcher_only_from_its_chat(sqlite_db):
    await state.put(CHAT_RULES_KIND, "42", {"text": MEMO})
    prompts = {}
    for name, event in (("here", HERE), ("other", OTHER), ("none", None)):
        policy = await load_policy("vera", "dispatcher", event=event)
        queue = FakeQueue(ok_result())
        await decide(item(), ports(queue, Clock(T0)), idem_prefix="live", live=True, project="vera", policy=policy)
        prompts[name] = queue.calls[0][0][0]["content"]
        assert (MEMO in policy.prompt) is (name == "here")
    assert prompts["here"].count(MEMO) == 1 and "Памятка чата" in prompts["here"]
    assert prompts["other"] == prompts["none"] and MEMO not in prompts["none"]


async def test_an_edited_memo_outdates_only_decisions_of_its_chat(sqlite_db):
    before = (await load_policy("vera", "dispatcher", event=HERE)).receipt
    assert set(before) == {"project", "agent", "project_version", "agent_version"}
    await state.put(CHAT_RULES_KIND, "42", {"text": MEMO})
    first = (await load_policy("vera", "dispatcher", event=HERE)).receipt
    await state.put(CHAT_RULES_KIND, "42", {"text": "Другая памятка"})
    second = (await load_policy("vera", "dispatcher", event=HERE)).receipt
    assert first != before and second != first and MEMO not in str(first)
    assert (await load_policy("vera", "dispatcher", event=OTHER)).receipt == before


async def test_the_gate_reads_the_memo_with_the_message(sqlite_db):
    await _bind(sqlite_db)
    await state.put(CHAT_RULES_KIND, "42", {"text": MEMO})
    row = {"id": 1, "account": "box", "content": "отчёт", **HERE}
    assert await routing_gate.prepare(row) is None
    assert row["_policy"].project == "vera" and MEMO in row["_policy"].extra


async def test_triage_of_one_event_and_of_a_batch(sqlite_db, monkeypatch):
    await state.put(CHAT_RULES_KIND, "42", {"text": MEMO})
    sent = []

    async def model(*, messages, **_):
        sent.append(messages[0]["content"])
        answer = {"importance": 10, "project": "other", "nature": "world_event", "topics": [],
                  "people_mentioned": [], "signals": [], "needs_action": False}
        return json.dumps({**answer, "results": [{**answer, "event_id": n} for n in (1, 2, 3)]}), {}

    monkeypatch.setattr(triage_calls, "chat_async", model)
    monkeypatch.setattr(triage_calls, "saved_rules", saved_rules)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))
    monkeypatch.setattr(triage_calls.work_memory, "guidance", AsyncMock(return_value=("", set())))
    here, other = _event(1, chat_id=42), _event(2, chat_id=43)
    again = _event(3, chat_id=-1000000000042)

    await triage_calls.triage_one(here)
    await triage_calls.triage_one(other)
    await triage_calls.triage_group_batch([here, other, again])
    await triage_calls.triage_group_batch([other])
    one, foreign, batch, foreign_batch = sent
    assert one.count(MEMO) == 1 and "Только для событий" not in one
    assert batch.count(MEMO) == 1 and "Только для событий 1, 3. Памятка чата" in batch
    assert MEMO not in foreign + foreign_batch
    assert one.startswith(foreign), "без памятки инструкция прежняя, памятка только добавлена в конец"


async def test_a_new_kind_of_key_needs_no_change_in_the_consumers(sqlite_db, monkeypatch):
    kind = Kind("inbox_account_rules", lambda facts: filter(None, [(facts.get("event") or {}).get("source")]),
                title="Правило источника")
    monkeypatch.setattr(instructions, "KINDS", (*instructions.KINDS, kind))
    await state.put(kind.name, "gmail", {"text": "Только для почты"})
    event = {"source": "gmail", "meta": {}}
    policy = await load_policy("vera", "dispatcher", event=event)
    queue = FakeQueue(ok_result())
    await decide(item(), ports(queue, Clock(T0)), idem_prefix="live", live=True, project="vera", policy=policy)
    expected = "Правило источника:\nТолько для почты"
    assert expected in queue.calls[0][0][0]["content"] and expected in policy.prompt
    assert expected in await saved_rules([_event(1, source="gmail")])
    assert expected not in (await load_policy("vera", "dispatcher", event=HERE)).prompt


async def test_the_owner_edits_the_memo_next_to_the_binding(sqlite_db):
    await _bind(sqlite_db)
    await _bind(sqlite_db, project="sim", key="43")
    async with client(console_app()) as owner:
        saved = await owner.put(URL, json={"chat": "-1000000000042", "text": f" {MEMO} "})
        assert saved.json() == {"chat": "42", "text": MEMO}
        assert (await owner.get(URL, params={"chat": "42"})).json() == {"chat": "42", "text": MEMO}
        listed = await owner.get(URL + "/chats", params={"project": "muai"})
        assert listed.json() == {"chats": [{"key": "42", "label": "Отчёты", "text": MEMO}]}
        assert MEMO in (await load_policy("vera", "dispatcher", event=HERE)).prompt
        await owner.put(URL, json={"chat": "42", "text": ""})
        assert (await owner.post(URL + "/revert", json={"chat": "42"})).json()["text"] == MEMO
        assert (await owner.put(URL, json={"chat": "44", "text": "x"})).status_code == 409
        for wrong in ({"chat": "abc"}, {"chat": ["42"]}, {"chat": "42", "project": "vera"},
                      {"chat": "42", "agent": "dispatcher"}):
            assert (await owner.put(URL, json={**wrong, "text": "x"})).status_code == 422
        assert (await owner.get(URL + "/chats", params={"project": "other"})).status_code == 422
    assert await state.find(CHAT_RULES_KIND, "44") is None
