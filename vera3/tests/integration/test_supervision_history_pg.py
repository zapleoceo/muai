"""The minute supervision on Postgres: the same decisions, fewer rows. 300 open cards, 50 000 events, synthetic."""
from __future__ import annotations

import json
import os
import time
import warnings

import pytest
import pytest_asyncio
from dashboard import pm_supervision as pm
from dashboard import watchdog_blocked as wd
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql
from supervision_kit import (
    NOW,
    decisions,
    passes,
    random_cards,
    read_whole_history,
    store,
)
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.task_attention import attention_map

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"), reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL")]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models_console  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


@pytest.mark.parametrize("engine", [False, True])
async def test_decisions_are_the_same_on_postgres(pg_db, monkeypatch, engine) -> None:
    monkeypatch.setattr(pm.pm_review_wait, "engine_on", lambda: engine)
    found = []
    for whole in (False, True):
        with monkeypatch.context() as patch:
            if whole:
                read_whole_history(patch)
            await store(random_cards(60, 30, 3))
            found.append((await passes(0, 20, 200), await decisions()))
    assert found[0] == found[1] and found[0][1]["messages"]


def _read(plan: dict) -> int:
    """Event rows that the plan took from the table or its indexes."""
    own = 0
    if plan.get("Relation Name") == "room_task_events":
        own = round((plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)) * plan["Actual Loops"])
    return own + sum(_read(child) for child in plan.get("Plans", ()))


async def _measure(db) -> dict[str, float]:
    """What one pass reads from the history, for the cards it would really ask about."""
    rows = list(await db.scalars(select(RoomTaskRow).where(RoomTaskRow.status.not_in(("done", "cancelled")))))
    labels = await attention_map(db, rows, NOW)
    watched = [row.task_id for row in rows if not pm._too_early(row, labels["main", row.task_id], NOW)]
    blocked = [row.task_id for row in rows if wd._eligible(row, NOW) and labels["main", row.task_id].state == "blocked"]
    total = {"cards": len(watched), "scanned": 0, "returned": 0, "ms": 0.0}
    queries = [pm._history("main", watched), wd._history("main", blocked)]
    # Include the additional journal lookup whenever the real sweep uses it.
    marked = await pm._verification_keys(db, watched)
    if marked:
        queries.append(pm._verification_history("main", marked))
    for query in queries:
        sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        [plan] = await _explain(db, sql)
        total["scanned"] += _read(plan["Plan"])
        started = time.perf_counter()
        total["returned"] += len((await db.execute(query)).all())
        total["ms"] += (time.perf_counter() - started) * 1000
    return total


async def _explain(db, sql: str) -> list[dict]:
    raw = (await (await db.connection()).exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)).scalar_one()
    return json.loads(raw) if isinstance(raw, str) else raw


async def test_a_pass_reads_a_fraction_of_the_history(pg_db, monkeypatch) -> None:
    await store(random_cards(300, 167, 11))
    async with pg_db() as db:
        await db.execute(text("ANALYZE room_task_events"))
        await db.commit()
    result = {}
    for name in ("after", "before"):
        with monkeypatch.context() as patch:
            if name == "before":
                read_whole_history(patch)
            async with pg_db() as db:
                assert await db.scalar(select(func.count()).select_from(RoomTaskEventRow)) >= 50_000
                await _measure(db)  # the first run warms the cache for both
                result[name] = await _measure(db)
    warnings.warn("supervision history: " + "; ".join(
        f"{name}: {data['cards']} cards, {data['scanned']} rows scanned, {data['returned']} returned, {data['ms']:.0f} ms"
        for name, data in result.items()), stacklevel=1)
    assert result["after"]["cards"] < result["before"]["cards"] == 300
    assert result["after"]["returned"] * 5 < result["before"]["returned"]
    assert result["after"]["scanned"] < result["before"]["scanned"]



async def test_verification_history_is_indexed_and_not_in_the_ordinary_sweep(pg_db):
    from vera_shared.db.models_console import ConsoleStudioItemRow
    from vera_shared.room.review_guard import VERIFICATION_SLOT
    from vera_shared.room.task_events import record_event

    await store(random_cards(60, 167, 11))
    keys = [f"r{i}" for i in range(60)]
    async with pg_db() as db:
        assert await pm._verification_keys(db, keys) == []
        for key in ("r0", "r1"):
            db.add(ConsoleStudioItemRow(kind="office_pm", id=key, body={
                "post_release_verification_goal": "Read-only verification"}))
        event = await record_event(db, room="main", task_id="r0", kind="metadata_updated",
                                   agent="dot", source_kind="agent",
                                   data={VERIFICATION_SLOT: {"qa_revision": "1"}})
        await db.flush()
        marked = await pm._verification_keys(db, keys)
        assert set(marked) == {"r0", "r1"}
        query = pm._verification_history("main", marked)
        assert dict((await db.execute(query)).all()) == {"r0": event.id}
        await db.execute(text("ANALYZE room_task_events"))
        sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        [plan] = await _explain(db, sql)
        assert _read(plan["Plan"]) <= 2 * 168



async def test_canonical_verification_revision_on_postgres(pg_db):
    from vera_shared.room.review_guard import (
        VERIFICATION_SLOT,
        under_review,
        verification_after,
    )
    from vera_shared.room.task_events import record_event

    await store(random_cards(1, 3, 11))
    async with pg_db() as db:
        accepted = await record_event(db, room="main", task_id="r0", kind="qa_passed", agent="office-qa",
                                      source_kind="service")
        # Numeric JSON is noncanonical even if it equals the real revision.
        await record_event(db, room="main", task_id="r0", kind="metadata_updated", agent="dot",
                           source_kind="agent", data={VERIFICATION_SLOT: {"qa_revision": accepted.id}})
        assert not await db.scalar(select(verification_after(accepted.id, "main", "r0")))
        await record_event(db, room="main", task_id="r0", kind="metadata_updated",
                           agent="dot", source_kind="agent",
                           data={VERIFICATION_SLOT: {"qa_revision": str(accepted.id)}})
        assert await db.scalar(select(verification_after(accepted.id, "main", "r0")))
        row = await db.get(RoomTaskRow, ("main", "r0"))
        assert not await under_review(db, row)
