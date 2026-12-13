"""Сторож карточек на живом Postgres: JSONB журнала «сделал бы», дедуп и enforce под FOR UPDATE."""
from __future__ import annotations

import os
from datetime import timedelta

import pytest
import pytest_asyncio
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_office_guards, models_room  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


@pytest.fixture
def github(monkeypatch):
    from vera_shared.office.janitor import service
    from vera_shared.office.janitor.prs import PrStatus

    async def fake(refs, **_):
        return dict.fromkeys(refs, PrStatus(merged=True, deployed=True, merge_sha="a" * 40,
                                            deploy_run_url="https://gh/runs/9"))

    monkeypatch.setattr(service, "pr_statuses", fake)


async def test_observe_then_enforce_on_postgres(pg_db, github):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.janitor import service
    from vera_shared.office.policy.settings import list_guard_hits, set_guard_mode
    from vera_shared.room import tasks

    await tasks.open_task(room="main", task_id="pr", agent="acer", title="E9", paths=None,
                          next_action="https://github.com/zapleoceo/sim/pull/293")
    await tasks.open_task(room="main", task_id="gone", agent="acer", title="x", paths=None)
    await tasks.claim(room="main", task_id="gone", agent="codex", lease_seconds=900)
    late = utc_naive_now() + timedelta(hours=8)

    observed = await service.run_once(late)
    assert {v["verdict"] for v in observed["verdicts"]} == {
        "janitor_propose_close", "janitor_return_to_pool"}
    assert (await service.run_once(late))["verdicts"] == []
    [hit] = [h for h in await list_guard_hits("task_janitor") if h["task_id"] == "pr"]
    assert hit["data"]["evidence"]["prs"][0]["pr"] == "sim#293"

    await set_guard_mode("task_janitor", "enforce", expected_version=1, changed_by="owner",
                         reason="проверено")
    later = late + timedelta(hours=1)
    async with pg_db() as s:  # новый отпечаток: держатель снова взял и снова пропал
        row = await s.get(RoomTaskRow, ("main", "gone"))
        row.lease_until = later - timedelta(hours=7)
    applied = await service.run_once(later)
    assert [(v["task_id"], v["applied"]) for v in applied["verdicts"]] == [("gone", True)]
    async with pg_db() as s:
        row = await s.get(RoomTaskRow, ("main", "gone"))
        assert (row.status, row.lease_holder) == ("open", None)
