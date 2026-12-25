"""Сквозной путь групповой пачки на живом Postgres: pending в таблице →
продовый claim → продовый батч-промпт → запись результата.

Событие синтетическое, с уникальной меткой в самом конце длинного текста.
Подменён только вызов LLM (он же перехватывает промпт и ID пачки) и то, что
к промпту отношения не имеет: лимитер бэкфила, эмбеддинги, оверрайд проекта.
Настоящих писем, чатов, Telegram и прода здесь нет.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://vera:test@localhost:5433/vera_test",
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)

GROUP_META = {"chat_kind": "group", "chat_id": -1000000000001}


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_graph, models_sources  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


def _stub_worker(monkeypatch, calls: list[dict[str, Any]]) -> None:
    from brain_triage import triage_calls, worker

    async def fake_chat(**kwargs: Any) -> tuple[str, dict[str, str]]:
        prompt = kwargs["messages"][1]["content"]   # данные; правила — в системном [0]
        calls.append({"prompt": prompt, "batch_id": kwargs["event_id"],
                      "workflow": kwargs["workflow"]})
        ids = [int(i) for i in re.findall(r'"event_id":(\d+)', prompt)]
        results = [{"event_id": i, "importance": 10, "summary": "synthetic"}
                   for i in ids]
        return json.dumps({"results": results}), {"provider": "stub", "model": "stub"}

    monkeypatch.setattr(triage_calls, "chat_async", fake_chat)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability",
                        AsyncMock(return_value="chat:fast"))
    monkeypatch.setattr(triage_calls, "load_owner_context", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance",
                        AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_embed_batch",
                        AsyncMock(side_effect=lambda texts: [None] * len(texts)))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)


@pytest.mark.asyncio
async def test_group_batch_prompt_keeps_head_and_tail_marker(pg_db, monkeypatch):
    from brain_triage import worker
    from brain_triage.prompts import BATCH_EVENT_CHARS
    from sqlalchemy import text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    head = f"HEAD-{uuid.uuid4().hex}"
    middle = f"MIDDLE-{uuid.uuid4().hex}"
    tail = f"TAIL-{uuid.uuid4().hex}"
    line = "синтетическая строка обсуждения. "
    long_text = f"{head} {line * 100}{middle} {line * 60}итог: {tail}"
    assert BATCH_EVENT_CHARS < len(long_text) < 5_900

    now = utc_naive_now()
    async with get_session() as s:
        events = [
            EventRow(source="telegram", source_event_id="synthetic:long",
                     account="synthetic", content_text=long_text,
                     occurred_at=now, received_at=now,
                     triage_status="pending", metadata_=GROUP_META),
            EventRow(source="telegram", source_event_id="synthetic:short",
                     account="synthetic", content_text="короткая реплика",
                     occurred_at=now - timedelta(minutes=1), received_at=now,
                     triage_status="pending", metadata_=GROUP_META),
        ]
        s.add_all(events)
        await s.flush()
        long_id, short_id = events[0].id, events[1].id

    calls: list[dict[str, Any]] = []
    _stub_worker(monkeypatch, calls)

    assert await worker.process_pending() == 2

    assert len(calls) == 1, "оба сообщения группы уходят одним вызовом"
    prompt = calls[0]["prompt"]
    assert f'"event_id":{long_id}' in prompt
    assert f'"event_id":{short_id}' in prompt
    assert head in prompt
    assert tail in prompt
    assert middle not in prompt, "текст длиннее лимита должен быть вырезан из середины"
    assert calls[0]["workflow"] == "triage"
    first_in_prompt = int(re.search(r'"event_id":(\d+)', prompt).group(1))
    assert calls[0]["batch_id"] == first_in_prompt
    assert calls[0]["batch_id"] in {long_id, short_id}

    async with get_session() as s:
        rows = (await s.execute(text(
            "SELECT id, triage_status, triage_error, triage_started_at,"
            "       triage_metadata->>'triaged_by_model' AS model"
            " FROM events ORDER BY id"))).mappings().all()
    assert {r["id"] for r in rows} == {long_id, short_id}
    for r in rows:
        assert r["triage_status"] == "done"
        assert r["triage_error"] is None
        assert r["triage_started_at"] is None
        assert r["model"] == "stub"
