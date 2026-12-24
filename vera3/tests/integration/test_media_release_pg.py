"""An interrupted recognition returns to the queue at once on a live Postgres."""
from __future__ import annotations

import os

import pytest
import pytest_asyncio
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def session(pg_schema_reset, monkeypatch):
    from media_worker import repository as repo
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
    maker = async_sessionmaker(engine)
    async with maker.begin() as s:
        s.add(EventRow(source="telegram", source_event_id="m1", category="message", content_text="[photo]",
                       metadata_={"media_kind": "photo", "media_retry_count": 1},
                       occurred_at=utc_naive_now(), received_at=utc_naive_now(), triage_status="media_pending"))
    monkeypatch.setattr(repo, "get_session", maker.begin)
    yield maker
    await engine.dispose()


async def test_released_row_is_claimed_again_without_waiting_for_the_lease(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    assert await repo._claim_batch(1) == []
    await repo._release(row)
    [again] = await repo._claim_batch(1)
    assert again["id"] == row["id"]
    assert again["metadata"]["media_retry_count"] == 1, "an interrupted attempt was counted as a failure"


async def test_a_late_release_keeps_the_lease_of_another_worker(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await repo._release(row)
    await repo._claim_batch(1)
    await repo._release(row)
    assert await repo._claim_batch(1) == []


async def test_a_finished_or_postponed_row_stays_as_it_is(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await repo._on_failure(row["id"], row["metadata"], "vision: broker 503")
    await repo._release(row)
    assert await repo._claim_batch(1) == [], "the pause before the retry was dropped"


async def test_release_keeps_the_broker_job_for_the_next_worker(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await repo._keep_job(row, 77)
    await repo._release(row)
    [again] = await repo._claim_batch(1)
    assert again["metadata"]["media_job_id"] == 77
    await repo._keep_job(row, 78)   # the first worker lost its lease and must not write
    await repo._release(again)
    [last] = await repo._claim_batch(1)
    assert last["metadata"]["media_job_id"] == 77
