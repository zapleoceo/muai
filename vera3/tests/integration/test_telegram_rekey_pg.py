from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "services/brain-search/src")
)
import telegram_rekey_contract as contract

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://vera:test@localhost:5433/vera_test",
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


@pytest.mark.asyncio
async def test_rekey_dry_run_paging_and_replay(pg_db):
    await contract.check_rekey_dry_run_paging_and_replay()


@pytest.mark.asyncio
async def test_existing_backfill_never_overwritten(pg_db):
    await contract.check_existing_backfill_never_overwritten()


@pytest.mark.asyncio
async def test_equal_raw_ids_do_not_mix_before_or_after(pg_db):
    await contract.check_equal_raw_ids_do_not_mix_before_or_after()


@pytest.mark.asyncio
async def test_mixed_media_counts_only_the_correct_room(pg_db):
    await contract.check_mixed_media_counts_only_the_correct_room()


@pytest.mark.asyncio
async def test_reports_keep_types_and_count_conflicting_backfill_once(pg_db):
    await contract.check_reports_keep_types_and_count_conflicting_backfill_once()
