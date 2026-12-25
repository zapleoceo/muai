"""Связи не теряются: кандидат в базе вместе с итогом разбора, повтор, предел попыток, без второй связи."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from brain_triage import relations_loop as rl
from brain_triage import worker
from sqlalchemy import func, select
from test_triage_process_pending import _seed, _wire
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_graph import RelationshipRow
from vera_shared.graph import rel_extract, repo
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, LLMJobPending
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SECRET = "Анна Тестова работает в Test Corp бухгалтером"
ANSWER = json.dumps({"relationships": [{
    "subject": "Анна Тестова", "predicate": "works_at", "object": "Test Corp",
    "fact": "Анна Тестова works_at Test Corp", "confidence": 0.9}]})


@pytest.fixture(autouse=True)
def _open(monkeypatch):
    monkeypatch.setattr(rl, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(rl, "llm_cooldown_remaining_s", AsyncMock(return_value=0.0))


@pytest.fixture
def model(monkeypatch):
    call = AsyncMock(return_value=(ANSWER, {}))
    monkeypatch.setattr(rel_extract, "chat_async", call)
    return call


async def _triaged(db, monkeypatch) -> int:
    """Событие прошло настоящую запись итога; людей и компанию граф знает."""
    await repo.upsert_entity(type="person", name="Анна Тестова", source="telegram", identifier="user:1")
    await repo.upsert_entity(type="organization", name="Test Corp", source="telegram", identifier="org:1")
    row = await _seed(db, content_text=SECRET)
    _wire(monkeypatch, row, result=(row.id, "done", {"importance": 80, "nature": "world_event"}, None))
    assert await worker.process_pending() == 1
    return row.id


async def _item(db) -> dict | None:
    async with db() as s:
        item = await s.scalar(select(Item).where(Item.kind == rl.KIND))
        return item and dict(item.body)


async def _due(db) -> None:
    async with db() as s:
        item = await s.scalar(select(Item).where(Item.kind == rl.KIND))
        item.body = {**item.body, "due": "2020-01-01T00:00:00.000000"}


async def _links(db) -> int:
    async with db() as s:
        return await s.scalar(select(func.count()).select_from(RelationshipRow))


def _pause(body) -> float:
    due = rl.datetime.fromisoformat(body["due"])
    return round((due - utc_naive_now()).total_seconds() / 60)


async def test_restart_between_triage_and_extraction_keeps_the_links(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    # перезапуск: всё, что жило в памяти, пропало
    for task in asyncio.all_tasks() - {asyncio.current_task()}:
        task.cancel()
    model.assert_not_awaited()
    assert await rl.run_once() == 1
    assert await _links(sqlite_db) == 1 and await _item(sqlite_db) is None
    assert await rl.run_once() == 0 and model.await_count == 1


async def test_candidate_and_result_are_one_transaction(sqlite_db, monkeypatch):
    monkeypatch.setattr(worker, "enqueue_relations", AsyncMock(side_effect=RuntimeError("db")))
    with pytest.raises(RuntimeError):
        await _triaged(sqlite_db, monkeypatch)
    async with sqlite_db() as s:
        assert await s.scalar(select(EventRow.triage_status)) == "processing"


async def test_restart_during_extraction_takes_the_answer_of_the_same_job(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    waiting = asyncio.Event()

    async def ask(**kw):
        await kw["on_submitted"](77, "v1")
        waiting.set()
        await asyncio.sleep(60)

    model.side_effect = ask
    run = asyncio.create_task(rl.run_once())
    await asyncio.wait_for(waiting.wait(), 5)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    assert await rl.run_once() == 0          # выдача ещё действует
    await _due(sqlite_db)
    model.side_effect = None
    assert await rl.run_once() == 1
    assert model.await_args.kwargs["resume_job_id"] == 77 and await _links(sqlite_db) == 1


async def test_timeout_is_repeated_three_times_and_then_reported(sqlite_db, monkeypatch, model, caplog):
    await _triaged(sqlite_db, monkeypatch)
    monkeypatch.setattr(rl, "REL_EXTRACT_TIMEOUT_S", 0.05)

    async def hang(**_kw):
        await asyncio.sleep(60)

    model.side_effect = hang
    pauses = []
    for _ in range(3):
        assert await rl.run_once() == 1
        body = await _item(sqlite_db)
        if "due" in body:
            pauses.append(_pause(body))
            assert await rl.run_once() == 0  # до срока не берут
            await _due(sqlite_db)
    assert pauses == [5, 30] and (body["state"], body["reason"], body["attempts"]) == ("failed", "timeout", 3)
    assert await rl.run_once() == 0 and model.await_count == 3
    assert "не удалось" in caplog.text and "timeout" in caplog.text


@pytest.mark.parametrize(("error", "minutes"), [
    (LLMCallFailed("no provider available"), 1), (LLMCallFailed("broker 500: x"), 1),
    (LLMCoolingDown("structured", 60), 1), (LLMJobPending(5, "still pending"), 1)])
async def test_a_silent_model_spends_no_attempt(sqlite_db, monkeypatch, model, error, minutes):
    await _triaged(sqlite_db, monkeypatch)
    model.side_effect = error
    for _ in range(rl.MAX_ATTEMPTS + 2):
        await _due(sqlite_db)
        assert await rl.run_once() == 1
    body = await _item(sqlite_db)
    assert (body["state"], body["attempts"], _pause(body)) == ("waiting", 0, minutes)
    await _due(sqlite_db)
    model.side_effect = None
    await rl.run_once()
    assert await _links(sqlite_db) == 1 and await _item(sqlite_db) is None


async def test_a_refusal_spends_attempts(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    model.side_effect = LLMCallFailed("broker 400: rejected")
    for _ in range(rl.MAX_ATTEMPTS):
        await _due(sqlite_db)
        await rl.run_once()
    body = await _item(sqlite_db)
    assert (body["state"], body["reason"], model.await_count) == ("failed", "refused", 3)


@pytest.mark.parametrize(("failure", "reason", "attempts"), [
    (LLMCallFailed("broker 503: x"), "no_model", 0), (None, "judge_failed", 1)])
async def test_a_failed_check_of_a_link_is_repeated(sqlite_db, monkeypatch, model, failure, reason, attempts):
    await _triaged(sqlite_db, monkeypatch)

    async def judge(candidates, *, unjudged, **_kw):
        unjudged.append(failure)
        return ["weak_name"] * len(candidates)

    real = rel_extract.judge_batch
    monkeypatch.setattr(rel_extract, "judge_batch", judge)
    await rl.run_once()
    body = await _item(sqlite_db)
    assert (body["state"], body["reason"], body["attempts"]) == ("waiting", reason, attempts)
    monkeypatch.setattr(rel_extract, "judge_batch", real)
    await _due(sqlite_db)
    await rl.run_once()
    assert await _links(sqlite_db) == 1 and await _item(sqlite_db) is None


async def test_a_long_outage_is_asked_about_rarely(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    model.side_effect = LLMCallFailed("no provider available")
    async with sqlite_db() as s:
        item = await s.scalar(select(Item).where(Item.kind == rl.KIND))
        item.body = {**item.body, "at": rl._stamp(utc_naive_now() - timedelta(days=3))}
    await rl.run_once()
    assert _pause(await _item(sqlite_db)) == 360


@pytest.mark.parametrize("closed", ["is_backfill_paused", "llm_cooldown_remaining_s"])
async def test_nothing_is_taken_during_a_pause(sqlite_db, monkeypatch, model, closed):
    await _triaged(sqlite_db, monkeypatch)
    monkeypatch.setattr(rl, closed, AsyncMock(return_value=30.0))
    assert await rl.run_once() == 0
    assert (await _item(sqlite_db))["attempts"] == 0
    model.assert_not_awaited()


async def test_an_unusable_answer_is_asked_again_as_a_new_job(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)

    async def ask(**kw):
        await kw["on_submitted"](model.await_count, "v1")
        return "не json", {}

    model.side_effect = ask
    for _ in range(3):
        await rl.run_once()
        body = await _item(sqlite_db)
        if "due" in body:
            await _due(sqlite_db)
    assert [call.kwargs["resume_job_id"] for call in model.await_args_list] == [None] * 3
    assert (body["state"], body["reason"]) == ("failed", "bad_answer")


async def test_a_worker_that_dies_three_times_is_not_restarted_forever(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    for _ in range(3):
        assert len(await rl.claim(3)) == 1
        await _due(sqlite_db)
    assert await rl.run_once() == 0
    body = await _item(sqlite_db)
    assert (body["state"], body["reason"]) == ("failed", "worker_lost")
    model.assert_not_awaited()


async def test_a_repeat_after_the_links_are_written_adds_nothing(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    done = rl._done
    monkeypatch.setattr(rl, "_done", AsyncMock(side_effect=RuntimeError("db")))
    with pytest.raises(RuntimeError):
        await rl.run_once()
    monkeypatch.setattr(rl, "_done", done)
    await _due(sqlite_db)
    assert await rl.run_once() == 1
    assert await _links(sqlite_db) == 1 and await _item(sqlite_db) is None


async def test_a_new_triage_takes_the_row_from_the_old_attempt(sqlite_db, monkeypatch, model):
    event_id = await _triaged(sqlite_db, monkeypatch)
    (old,) = await rl.claim(3)
    async with sqlite_db() as s:
        await rl.enqueue(s, event_id)
    await rl._done(old)
    await rl._again(old, "timeout", spent=True, keep_job=True)
    body = await _item(sqlite_db)
    assert (body["state"], body["attempts"]) == ("waiting", 0)


async def test_a_hidden_event_is_not_read(sqlite_db, monkeypatch, model):
    await _triaged(sqlite_db, monkeypatch)
    async with sqlite_db() as s:
        (await s.scalar(select(EventRow))).triage_status = "hidden"
    await rl.run_once()
    model.assert_not_awaited()
    assert await _item(sqlite_db) is None


async def test_neither_the_log_nor_the_queue_holds_the_message(sqlite_db, monkeypatch, model, caplog):
    await _triaged(sqlite_db, monkeypatch)
    model.side_effect = ValueError(SECRET)
    with caplog.at_level("INFO"):
        await rl.run_once()
    body = await _item(sqlite_db)
    assert body["reason"] == "error:ValueError" and body["attempts"] == 1
    assert "Тестова" not in caplog.text + json.dumps(body, ensure_ascii=False)


async def test_no_more_than_the_ceiling_at_once(sqlite_db, monkeypatch, model):
    async with sqlite_db() as s:
        for n in range(rl.REL_EXTRACT_CONCURRENCY + 2):
            await rl.enqueue(s, n + 1)
    assert await rl.run_once() == rl.REL_EXTRACT_CONCURRENCY


async def test_the_attempt_ends_before_the_lease_and_after_the_broker_deadline():
    from vera_shared.llm.broker_client import JOB_POLL_DEADLINE_S
    assert JOB_POLL_DEADLINE_S <= rl.REL_EXTRACT_TIMEOUT_S < rl.LEASE.total_seconds()
