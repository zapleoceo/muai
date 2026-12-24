"""Письма рассылок разбираются пачкой, и ни одно не теряется: пропуск, негодный ответ, сбой всей пачки."""
from __future__ import annotations

import json
import re
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from brain_triage import triage_calls, worker
from brain_triage.claim import chunk_bulk_rows
from brain_triage.concurrency import BATCH_MISS_ERROR
from brain_triage.prompts import build_batch_prompt
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.llm.client import LLMCallFailed, LLMJobPending
from vera_shared.timeutil import utc_naive_now

BULK = {"bulk": ["precedence"]}
ITEM = {"importance": 10, "project": "other", "nature": "world_event", "topics": [],
        "people_mentioned": [], "signals": [], "needs_action": False}


class Model:
    """Вместо Брокера: помнит состав каждого вызова, пачку отвечает через `group`."""

    def __init__(self, group):
        self.group, self.groups, self.singles = group, [], []

    async def __call__(self, *, agent, messages, event_id, **_):
        if agent == "triage":
            self.singles.append(event_id)
            return json.dumps(ITEM), {}
        ids = [int(n) for n in re.findall(r"\[event_id=(\d+)\]", messages[0]["content"])]
        self.groups.append(ids)
        return self.group(ids), {}


def _answer(ids):
    return json.dumps({"results": [{"event_id": n, **ITEM, "importance": n} for n in ids]})


@pytest.fixture
def triage(sqlite_db, monkeypatch):
    async def claim(_limit):
        async with sqlite_db() as s:
            rows = list(await s.scalars(select(EventRow).where(EventRow.triage_status == "pending")))
            for row in rows:
                row.triage_status, row.triage_started_at = "processing", utc_naive_now()
            await s.flush()
            for row in rows:
                await s.refresh(row)
                s.expunge(row)
            return rows

    async def seed(*specs):
        async with sqlite_db() as s:
            for n, (source, metadata, body) in enumerate(specs, 1):
                s.add(EventRow(id=n, source=source, source_event_id=str(n), account="a", content_text=body,
                               occurred_at=utc_naive_now() - timedelta(minutes=n), triage_status="pending",
                               metadata_=metadata))

    async def run(group):
        model = Model(group)
        monkeypatch.setattr(triage_calls, "chat_async", model)
        await worker.process_pending()
        async with sqlite_db() as s:
            rows = list(await s.scalars(select(EventRow).order_by(EventRow.id)))
        return model, {r.id: (r.triage_status, r.importance, r.triage_error) for r in rows}

    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_claim_batch", claim)
    monkeypatch.setattr(worker, "_embed_batch", AsyncMock(return_value=[]))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "try_wake", AsyncMock())
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))
    return seed, run


@pytest.mark.asyncio
async def test_letters_share_a_call_and_live_messages_do_not_join_them(triage):
    seed, run = triage
    await seed(*[("gmail", BULK, "письмо")] * 12, ("gmail", {"from": "a@b.c"}, "живое письмо"),
               ("telegram", {"chat_kind": "private"}, "личное"), ("gmail", BULK, "д" * 4001),
               ("telegram", {"chat_kind": "group"}, "чат"), ("telegram", {"chat_kind": "group"}, "чат"))

    model, rows = await run(_answer)

    assert sorted(model.groups) == [list(range(1, 11)), [11, 12], [16, 17]]
    assert sorted(model.singles) == [13, 14, 15]
    assert {status for status, *_ in rows.values()} == {"done"}
    assert [rows[n][1] for n in range(1, 13)] == list(range(1, 13)), "каждому письму свой результат"


@pytest.mark.parametrize("broken", [
    lambda ids: _answer([*ids[:-1], 9, 9]),                              # пропущено, номер выдуман
    lambda ids: _answer(ids[:-1]),                                       # письмо пропущено
    lambda ids: _answer(ids).replace('"importance": 3', '"importance": "?"'),   # негодная запись
])
@pytest.mark.asyncio
async def test_a_letter_the_model_missed_is_triaged_alone(triage, broken):
    seed, run = triage
    await seed(*[("gmail", BULK, "письмо")] * 3)

    _, rows = await run(broken)
    assert [rows[n][0] for n in (1, 2)] == ["done", "done"]
    assert rows[3] == ("pending", None, BATCH_MISS_ERROR)

    model, rows = await run(_answer)
    assert (model.groups, model.singles) == ([], [3])
    assert rows[3][0] == "done"


@pytest.mark.asyncio
async def test_a_repeated_letter_number_is_not_trusted(triage):
    """Модель подписала ответ на письмо 3 номером 2: чужой результат не записывается никому."""
    seed, run = triage
    await seed(*[("gmail", BULK, "письмо")] * 3)

    _, rows = await run(lambda _: _answer([1, 2, 2]))
    assert rows[1][0] == "done"
    assert rows[2] == rows[3] == ("pending", None, BATCH_MISS_ERROR)

    model, rows = await run(_answer)
    assert sorted(model.singles) == [2, 3]
    assert {status for status, *_ in rows.values()} == {"done"}


def _content_failure(_ids):
    raise LLMCallFailed("broker async call failed: every provider returned unusable output")


@pytest.mark.parametrize("broken", [lambda _: "не JSON", lambda _: '{"items": []}', _content_failure])
@pytest.mark.asyncio
async def test_a_failed_group_is_triaged_letter_by_letter(triage, broken):
    seed, run = triage
    await seed(*[("gmail", BULK, "письмо")] * 3)

    _, rows = await run(broken)
    assert set(rows.values()) == {("pending", None, BATCH_MISS_ERROR)}

    model, rows = await run(_answer)
    assert (model.groups, sorted(model.singles)) == ([], [1, 2, 3])
    assert {status for status, *_ in rows.values()} == {"done"}


@pytest.mark.parametrize("error", [
    LLMJobPending(7, "job 7 still pending"), LLMCallFailed("no provider available for chat:fast"),
    LLMCallFailed("broker async call failed: broker 429: slow down")])
@pytest.mark.asyncio
async def test_without_capacity_the_group_stays_a_group(triage, error):
    """Пока отвечать некому, пачка не распадается на десять вызовов."""
    seed, run = triage
    await seed(*[("gmail", BULK, "письмо")] * 3)

    def fail(_ids):
        raise error

    await run(fail)
    model, rows = await run(_answer)
    assert (model.groups, model.singles) == ([[1, 2, 3]], [])
    assert {status for status, *_ in rows.values()} == {"done"}


@pytest.mark.parametrize("size", [100, 500, 1400, 2900, 4000])
def test_a_batch_fits_into_one_groq_minute(size):
    """Запрос вместе с запасом на ответ не больше 8000 токенов, и ни одно письмо не пропущено."""
    rows = [EventRow(id=n, source="gmail", account="a", content_text="ж" * size, metadata_=BULK,
                     occurred_at=utc_naive_now()) for n in range(700_000, 700_016)]
    chunks = chunk_bulk_rows(rows)
    assert [r.id for chunk in chunks for r in chunk] == [r.id for r in rows]
    assert len(chunks[0]) > 1
    for chunk in chunks:
        assert len(build_batch_prompt(chunk)) / 2 + 350 * len(chunk) + 500 <= 8000


def test_letters_of_a_waiting_job_keep_their_group():
    def row(n, error=None):
        return EventRow(id=n, content_text="x", triage_error=error, metadata_=BULK)

    rows = [row(9), row(4, "job 7 still pending"), row(8), row(3, "job 7 still pending")]
    assert [[r.id for r in chunk] for chunk in chunk_bulk_rows(rows)] == [[8, 9], [3, 4]]
