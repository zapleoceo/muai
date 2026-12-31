"""Номер прогона GitHub больше INTEGER: на SQLite разницы нет, на PostgreSQL запрос падал."""
from __future__ import annotations

import os

import pytest
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.inbox.runtime_rapid.mark_read_ci import _incident
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
RUN = 52_153_367_430
REPO = "zapleoceo/muai"
SHA = "ab" * 20


async def test_a_real_run_number_finds_its_own_attempt(monkeypatch, pg_schema_reset):
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    try:
        async with get_session() as s:
            await record_event(s, room="main", task_id="card-1", kind="ci_failed", agent="intake",
                               source_kind=SERVICE, text="red",
                               data={"repo": REPO, "run_id": RUN, "run_attempt": 1, "head_sha": SHA})
            await s.commit()
            assert (await s.scalar(_incident("card-1", f"ci:{REPO}:{RUN}:1:{SHA}"))).data["run_id"] == RUN
            assert await s.scalar(_incident("card-1", f"ci:{REPO}:{RUN}:2:{SHA}")) is None
            assert await s.scalar(_incident("card-1", f"ci:{REPO}:{RUN + 1}:1:{SHA}")) is None
            assert await s.scalar(_incident("card-1", f"ci:{REPO}:{RUN}:1:{'cd' * 20}")) is None
    finally:
        await close_engine()
