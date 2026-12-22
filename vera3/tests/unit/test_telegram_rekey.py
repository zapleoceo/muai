from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "services/brain-search/src")
)
import telegram_rekey_contract as contract


@pytest.mark.asyncio
async def test_rekey_dry_run_paging_and_replay(sqlite_db):
    await contract.check_rekey_dry_run_paging_and_replay()


@pytest.mark.asyncio
async def test_existing_backfill_never_overwritten(sqlite_db):
    await contract.check_existing_backfill_never_overwritten()


@pytest.mark.asyncio
async def test_equal_raw_ids_do_not_mix_before_or_after(sqlite_db):
    await contract.check_equal_raw_ids_do_not_mix_before_or_after()


@pytest.mark.asyncio
async def test_mixed_media_counts_only_the_correct_room(sqlite_db):
    await contract.check_mixed_media_counts_only_the_correct_room()


@pytest.mark.asyncio
async def test_reports_keep_types_and_count_conflicting_backfill_once(sqlite_db):
    await contract.check_reports_keep_types_and_count_conflicting_backfill_once()
