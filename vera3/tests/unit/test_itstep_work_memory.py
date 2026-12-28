"""IT STEP guidance stays within the existing triage request and work scope."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from brain_triage import triage_calls, work_memory
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.knowledge import facts_worker, processing
from vera_shared.knowledge.accounts import Link, SourceAccounts
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.processing import Claimed
from vera_shared.knowledge.queue import Change, Mutation
from vera_shared.knowledge.work_scope import WORK_MEMORY, known_work_rows
from vera_shared.llm.client import LLMJobPending

NOW = datetime(2026, 12, 29)
ACCOUNTS = SourceAccounts(
    {("gmail", "work@fixture.invalid"): Link(True), ("slack", "work/reader"): Link(True),
     ("telegram", "userbot"): Link(True), ("gmail", "closed@fixture.invalid"): Link(False)},
    ("work@fixture.invalid", "work/%", "closed@fixture.invalid"),
)


def _row(key: int, source: str, account: str, chat: str | None = None) -> EventRow:
    return EventRow(id=key, source=source, account=account, source_event_id=str(key),
                    content_text="Решили открыть набор 15 января.", occurred_at=NOW, received_at=NOW, project="itstep",
                    metadata_={"chat_id": chat} if chat else {}, triage_metadata={WORK_MEMORY: True})


@pytest.mark.asyncio
async def test_work_sources_require_open_accounts_and_an_unambiguous_chat(sqlite_db):
    rows = [_row(1, "gmail", "work@fixture.invalid"), _row(2, "slack", "work/reader"),
            _row(3, "telegram", "userbot", "-1003889942420"), _row(4, "telegram", "userbot", "42"),
            _row(5, "gmail", "closed@fixture.invalid")]
    async with sqlite_db() as s:
        s.add(ProjectMembershipRow(project="itstep", kind="chat", key="3889942420", source="fixture"))
        await s.flush()
        assert await known_work_rows(s, rows, ACCOUNTS) == {1, 2, 3}
        s.add(ProjectMembershipRow(project="veranda", kind="chat", key="3889942420", source="fixture"))
        await s.flush()
        assert await known_work_rows(s, rows, ACCOUNTS) == {1, 2}


@pytest.mark.asyncio
async def test_mixed_or_private_batch_does_not_get_owner_guidance(sqlite_db, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
    monkeypatch.setenv("KNOWLEDGE_FACTS", "rules")
    monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2026-12-28")
    known = AsyncMock(return_value={1})
    contexts = AsyncMock(return_value={1: EventContext("itstep"), 2: EventContext("itstep", personal=True)})
    monkeypatch.setattr(work_memory, "known_work_rows", known)
    monkeypatch.setattr(work_memory, "load_contexts", contexts)
    work, other = _row(1, "slack", "work/reader"), _row(2, "gmail", "work@fixture.invalid")
    assert await work_memory.guidance([work, other]) == ("", set())
    contexts.assert_not_awaited()
    known.return_value = {1, 2}
    assert await work_memory.guidance([work, other]) == ("", set())

    contexts.return_value[2] = EventContext("itstep")
    other.content_text += " Контекст." * 50
    text, ids = await work_memory.guidance([work, other])
    assert "в память" in text and ids == {1}


@pytest.mark.asyncio
async def test_pending_work_request_keeps_its_job_id_and_scope(monkeypatch):
    row = _row(1, "slack", "work/reader")
    guidance = AsyncMock(return_value=("Сохраняй решения.", {1}))
    ask = AsyncMock(side_effect=[
        LLMJobPending(77, "broker async call failed: job 77 still pending after 120s"),
        ("{}", {}),
    ])
    monkeypatch.setattr(work_memory, "guidance", guidance)
    monkeypatch.setattr(triage_calls, "chat_async", ask)
    with pytest.raises(LLMJobPending) as pending:
        await triage_calls._request([row], [{"role": "system", "content": "Триаж"}])
    row.triage_error = str(pending.value)
    _, _, scope = await triage_calls._request([row], [{"role": "system", "content": "Триаж"}])
    assert scope == {1}
    assert ask.await_count == 2 and ask.await_args.kwargs["resume_job_id"] == 77
    guidance.assert_awaited_once()
    assert "Сохраняй решения." in ask.await_args_list[0].kwargs["messages"][0]["content"]


@pytest.mark.asyncio
async def test_work_fact_gate_rechecks_project_privacy_and_source(sqlite_db, monkeypatch):
    row = _row(1, "gmail", "work@fixture.invalid")
    context = AsyncMock(return_value={1: EventContext("itstep")})
    monkeypatch.setattr(processing, "load_contexts", context)
    async with sqlite_db() as s:
        s.add(row)
        await s.flush()
        assert await processing._work_scope_current(s, 1, ACCOUNTS, [], True)
        context.return_value = {1: EventContext("itstep", personal=True)}
        assert not await processing._work_scope_current(s, 1, ACCOUNTS, [], True)
        context.return_value = {1: EventContext("veranda")}
        assert not await processing._work_scope_current(s, 1, ACCOUNTS, [], True)
        context.return_value = {1: EventContext("itstep")}
        row.account = "closed@fixture.invalid"
        await s.flush()
        assert not await processing._work_scope_current(s, 1, ACCOUNTS, [], True)


@pytest.mark.asyncio
async def test_work_guidance_produces_only_a_guarded_rule_fact(monkeypatch):
    event = EventView(1, "slack", "work/reader", "1", "done", occurred_at=NOW,
                      text="Решили открыть набор 15 января.",
                      triage={WORK_MEMORY: True, "signals": [{"type": "decision", "summary":
                                                           "Решили открыть набор 15 января"}]})
    item = Claimed(Mutation(event.ref, Change.NEW, 1), 0, event.row_id, "lease")
    monkeypatch.setattr(facts_worker, "_read", AsyncMock(return_value=(event, EventContext("itstep"), {})))
    finish = AsyncMock(return_value=True)
    monkeypatch.setattr(facts_worker, "finish_item", finish)
    model = AsyncMock(side_effect=AssertionError("no model call for this lane"))
    assert await facts_worker._process(item, model, unmarked_is_work=True) == "facts"
    model.assert_not_awaited()
    [fact] = finish.await_args.args[1]
    assert fact.entity_id == "project:itstep"
    assert finish.await_args.kwargs == {"work_memory": True, "unmarked_is_work": True}
