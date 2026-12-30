"""IT STEP guidance stays within the existing triage request and work scope."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from brain_triage import concurrency, result_write, triage_calls, work_memory
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND
from vera_shared.knowledge import facts_pass, facts_worker, processing
from vera_shared.knowledge.accounts import Link, SourceAccounts
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext, rule_facts
from vera_shared.knowledge.facts_pass_repo import Target
from vera_shared.knowledge.processing import Claimed
from vera_shared.knowledge.queue import Change, Mutation, QueueStatus
from vera_shared.knowledge.work_scope import WORK_MEMORY, known_work_rows
from vera_shared.llm import broker_client, broker_conn, client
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
async def test_work_fact_selection_comes_only_from_the_project_prompt(sqlite_db, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
    monkeypatch.setenv("KNOWLEDGE_FACTS", "rules")
    monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2026-12-28")
    monkeypatch.setattr(work_memory, "known_work_rows", AsyncMock(return_value={1}))
    monkeypatch.setattr(work_memory, "load_contexts", AsyncMock(return_value={1: EventContext("itstep")}))
    rows = [_row(1, "slack", "work/reader")]
    policy, ids = await work_memory.guidance(rows)
    assert "даты и числа" in policy and ids == {1}
    final_rule = "\nСохраняй только подтверждённые сроки набора."
    custom = "Правило. " * 200
    custom = custom.ljust(2000 - len(final_rule)) + final_rule
    async with sqlite_db() as db:
        db.add(ConsoleStudioItemRow(kind=PROJECT_RULES_KIND, id="itstep", body={"text": custom}))
        await db.commit()
    edited = work_memory.instruction(*await work_memory.guidance(rows))
    assert custom in edited and "даты и числа" not in edited
    assert "только к полю signals" in edited and "Не меняй доступ" in edited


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
    assert ask.await_args.kwargs["resume_only"] is True
    guidance.assert_awaited_once()
    assert "Сохраняй решения." in ask.await_args_list[0].kwargs["messages"][0]["content"]


@pytest.mark.asyncio
async def test_unscoped_retry_retains_existing_broker_resume(monkeypatch):
    row = _row(1, "slack", "work/reader")
    row.triage_error = "broker async call failed: job 77 still pending after 120s"
    ask = AsyncMock(return_value=("{}", {}))
    monkeypatch.setattr(triage_calls, "chat_async", ask)
    _, _, scope = await triage_calls._request([row], [{"role": "system", "content": "Триаж"}])
    assert not scope
    assert ask.await_args.kwargs["resume_job_id"] == 77
    assert "resume_only" not in ask.await_args.kwargs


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


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body"), [
    (404, {"detail": "not found"}), (200, {"status": "error", "error": "synthetic failure"}),
])
async def test_scoped_terminal_broker_response_never_posts_a_replacement(monkeypatch, status, body):
    row = _row(1, "slack", "work/reader")
    row.triage_error = "broker async call failed: job 77 still pending after 120s; itstep=1"
    calls = []

    def answer(request):
        calls.append((request.method, request.url.path))
        assert request.method == "GET"
        return httpx.Response(status, json=body)

    for name, value in (("BROKER_URL", "https://broker.test"), ("BROKER_PROJECT_KEY", "synthetic")):
        monkeypatch.setattr(broker_conn, name, value)
    for name in ("_circuit_precheck", "_circuit_note"):
        monkeypatch.setattr(client, name, AsyncMock())
    monkeypatch.setattr(triage_calls, "load_owner_context", AsyncMock(return_value=None))
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=http))
        [(key, outcome, metadata, note)] = await concurrency._process_one_with_sem(asyncio.Semaphore(1), row)
    assert calls == [("GET", "/v1/jobs/77")]
    assert (key, outcome, metadata) == (1, concurrency.SCOPED_JOB_STOPPED, None)
    stored = result_write._values(row, outcome, metadata, note)
    assert stored["triage_status"] == "dead" and stored["triage_next_retry_at"] is None
    assert stored["triage_metadata"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [False, True])
async def test_first_scoped_batch_stops_unanswered_rows_without_legacy_retry(monkeypatch, malformed):
    rows = [_row(key, "telegram", "userbot", "-1003889942420") for key in (1, 2)]
    signal = {"type": "decision", "summary": "Решили открыть набор 15 января"}
    result = {"event_id": 2, "importance": 50, "project": "veranda", "signals": [signal]}
    body = "{unfinished" if malformed else json.dumps({"results": [result]})
    guidance = AsyncMock(return_value=("Сохраняй решения.", {1}))
    ask = AsyncMock(return_value=(body, {}))
    monkeypatch.setattr(work_memory, "guidance", guidance)
    monkeypatch.setattr(triage_calls, "chat_async", ask)
    monkeypatch.setattr(triage_calls, "load_owner_context", AsyncMock(return_value=None))
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))

    out = await concurrency._process_group_chunk_with_sem(asyncio.Semaphore(1), rows)
    assert ask.await_count == 1 and "resume_job_id" not in ask.await_args.kwargs
    assert "Сохраняй решения." in ask.await_args.kwargs["messages"][0]["content"]
    assert out[0][1] == concurrency.SCOPED_JOB_STOPPED
    assert result_write._values(rows[0], *out[0][1:])["triage_status"] == "dead"
    if malformed:
        assert out[1][1] == concurrency.SCOPED_JOB_STOPPED
    else:
        assert out[1][1] == "done" and out[1][2]["project"] == "veranda"
        assert out[1][2]["signals"] == [] and WORK_MEMORY not in out[1][2]

    guidance.return_value = ("", set())
    out = await concurrency._process_group_chunk_with_sem(asyncio.Semaphore(1), rows)
    assert out[0][1:] == ("pending", None, concurrency.BATCH_MISS_ERROR)
    if malformed:
        assert out[1][1:] == out[0][1:]
    else:
        assert out[1][1] == "done" and out[1][2]["signals"] == [signal]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["broker 503: unavailable", "ConnectTimeout", "broker 429: no capacity"])
async def test_a_broker_outage_before_the_job_is_retried(monkeypatch, error):
    """Задания ещё нет, подменять нечего: короткий сбой не должен навсегда закрывать событие."""
    rows = [_row(key, "telegram", "userbot", "-1003889942420") for key in (1, 2)]
    monkeypatch.setattr(work_memory, "guidance", AsyncMock(return_value=("Сохраняй решения.", {1})))
    monkeypatch.setattr(triage_calls, "chat_async", AsyncMock(side_effect=client.LLMCallFailed(error)))
    monkeypatch.setattr(triage_calls, "load_owner_context", AsyncMock(return_value=None))
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))
    one = await concurrency._process_one_with_sem(asyncio.Semaphore(1), rows[0])
    pack = await concurrency._process_group_chunk_with_sem(asyncio.Semaphore(1), rows)
    assert [key for key, *_ in one + pack] == [1, 1, 2]
    assert concurrency.SCOPED_JOB_STOPPED not in [outcome for _, outcome, *_ in one + pack]


def test_only_canonical_final_project_is_marked_and_archive_pass_skips_scoped_signals():
    other, work = {"project": "other", WORK_MEMORY: True}, {"project": "itstep"}
    for result in (other, work):
        triage_calls._scope(result, {1})
    assert WORK_MEMORY not in other and work[WORK_MEMORY] is True
    event = EventView(1, "slack", "work/reader", "1", "done", occurred_at=NOW, triage=work)
    target = Target("key", Mutation(event.ref, Change.NEW, 1), 1)
    outcome = facts_pass._judge(event, target, {}, {1: EventContext("itstep")})
    assert outcome == "work_memory_online" and outcome not in facts_pass.EXAMINED


@pytest.mark.parametrize("project", ["other", "veranda"])
def test_moved_work_signals_cannot_be_extracted_in_another_project(project):
    signals = [{"type": "decision", "summary": "Решили открыть набор 15 января"}]
    classification = {"project": project, "nature": "world_event", "importance": 50, "needs_action": False}
    scoped = {**classification, "signals": signals}
    legacy = {**classification, "signals": signals}
    triage_calls._scope(scoped, {1})
    triage_calls._scope(legacy, set())
    assert scoped == {**classification, "signals": []}
    assert legacy == {**classification, "signals": signals}

    context = EventContext(project, author=7)
    for result, expected in ((scoped, False), (legacy, True)):
        event = EventView(1, "slack", "work/reader", "1", "done", occurred_at=NOW,
                          text="Решили открыть набор 15 января.", triage=result)
        assert bool(rule_facts(event, context, Mutation(event.ref, Change.NEW, 1))) is expected


@pytest.mark.asyncio
async def test_reclassified_guided_sibling_closes_only_the_current_revision(monkeypatch):
    row = _row(2, "slack", "work/reader")
    row.triage_metadata = {"project": "itstep", "signals": [{"type": "decision", "summary": row.content_text}]}
    triage_calls._scope(row.triage_metadata, {1})
    row.project = "veranda"  # A later project override leaves the original triage response intact.
    event = EventView(row.id, row.source, row.account, row.source_event_id, "done", occurred_at=NOW,
                      text=row.content_text, triage=row.triage_metadata)
    context = EventContext(row.project, author=7)
    item = Claimed(Mutation(event.ref, Change.NEW, 2), 0, row.id, "lease")
    session = SimpleNamespace(get=AsyncMock(return_value=row),
                              execute=AsyncMock(return_value=SimpleNamespace(first=lambda: ("key", 1, False, 2, 2))))

    @asynccontextmanager
    async def db():
        yield session

    monkeypatch.setattr(processing, "get_session", db)
    monkeypatch.setattr(facts_worker, "_read", AsyncMock(return_value=(event, context, {})))
    fakes = {
        "lock_fact_writes": AsyncMock(), "load_accounts": AsyncMock(return_value=ACCOUNTS),
        "readable_rows": AsyncMock(return_value={2}), "_same_revision": AsyncMock(return_value=True),
        "known_work_rows": AsyncMock(return_value={2}), "load_contexts": AsyncMock(return_value={2: context}),
        "_close": AsyncMock(), "same_author": AsyncMock(return_value=True),
        "_postpone": AsyncMock(), "store_facts": AsyncMock(),
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(processing, name, fake)
    assert rule_facts(event, context, item.mutation)
    assert await facts_worker._process(item, None, unmarked_is_work=True) == "outdated"
    fakes["_close"].assert_awaited_once()
    assert fakes["_close"].await_args.args[2:4] == (QueueStatus.SKIPPED, "work_scope_changed")
    fakes["load_contexts"].assert_awaited_once()
    assert session.execute.await_args.args[1]["seq"] == 2
    fakes["store_facts"].assert_not_awaited()
    fakes["_postpone"].assert_not_awaited()

    fakes["_same_revision"].return_value = False
    assert await facts_worker._process(item, None, unmarked_is_work=True) == "outdated"
    assert fakes["_postpone"].await_args.args[2] == "revision_changed"
