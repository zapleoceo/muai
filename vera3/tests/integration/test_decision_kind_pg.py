# ruff: noqa: E402, F401
"""The kind of a decision on PostgreSQL: from the verdict and from the executor to the answer and its replacement."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from test_decision_kind import (
    test_card_a_repeat_adds_a_kind_and_work_does_not_cancel_it,
    test_from_the_verdict_to_the_answer,
    test_inbox_keeps_the_kind_and_a_repeat_only_adds_the_owner,
)
from test_new_answer import (
    test_after_a_closed_card_the_new_answer_gets_a_card,
    test_no_task_stops_the_preparation,
    test_pm_writes_the_brief_by_the_new_answer,
)
from vera_shared.db.engine import close_engine, get_session, init_engine

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not URL, reason="requires local PostgreSQL test database")]


@pytest_asyncio.fixture
async def sqlite_db(monkeypatch, pg_schema_reset):
    """The tests take the database by this name. Here it is PostgreSQL."""
    await close_engine()
    engine = await init_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    monkeypatch.setenv("PM_ENGINE", "off")
    yield get_session
    await close_engine()
