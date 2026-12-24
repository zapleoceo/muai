"""Служебный ящик на живом Postgres: гонки с алиасом и правкой, обрывы и повтор.

SQLite блокировок строк не знает, поэтому главное — что `FOR UPDATE` сущности
держит чужую вставку алиаса — проверяется только здесь.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from sqlalchemy.exc import DBAPIError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://vera:test@localhost:5433/vera_test",
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RUN_INTEGRATION_TESTS"),
        reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
    ),
]

WAIT_S = 10
ALIAS = "INSERT INTO entity_aliases (entity_id, source, identifier, confidence) " \
        "VALUES (:id, 'slack', 'user:U9', 1)"
RENAME = "UPDATE entities SET name = 'Jane Doe' WHERE id = :id"
RETYPE = "UPDATE entities SET type = 'bot' WHERE id = :id"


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


async def _plan(get_session):
    """Два ящика трекера → план из двух действий; → (план, id первого, id второго)."""
    from vera_shared.db.models_graph import EntityAliasRow, EntityRow
    from vera_shared.graph.dupe_apply import plan_document
    from vera_shared.graph.dupe_detect import build_plan
    from vera_shared.graph.dupe_snapshot import load_snapshot

    async with get_session() as s:
        for tool in ("jira", "confluence"):
            mail = f"{tool}@acme.atlassian.net"
            ent = EntityRow(type="person", name=f"Jane Doe ({tool})", attributes={"email": mail})
            s.add(ent)
            await s.flush()
            s.add(EntityAliasRow(entity_id=ent.id, source="gmail", identifier=mail))
    # через JSON, как у скрипта: сверка обязана пережить сериализацию
    plan = json.loads(json.dumps(plan_document(build_plan(await load_snapshot()), "pg")))
    assert [a["action"] for a in plan["actions"]] == ["reclassify", "reclassify"]
    return plan, *(a["entity"] for a in plan["actions"])


async def _rows(get_session):
    async with get_session() as s:
        return [tuple(r) for r in (await s.execute(
            sa_text("SELECT type, name FROM entities ORDER BY id"))).all()]


async def _aliases(get_session, entity_id):
    async with get_session() as s:
        return (await s.execute(sa_text("SELECT count(*) FROM entity_aliases WHERE entity_id = :id"),
                                {"id": entity_id})).scalar_one()


async def _run(get_session, sql, entity_id):
    async with get_session() as s:
        await s.execute(sa_text(sql), {"id": entity_id})


async def _until_blocked(get_session):
    """Дождаться, пока кто-то в этой базе встанет на блокировку, — без угадывания времени."""
    async with asyncio.timeout(WAIT_S):
        while True:
            async with get_session() as s:
                if (await s.execute(sa_text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock'"))).scalar_one():
                    return
            await asyncio.sleep(0.02)


OLD = [("person", "Jane Doe (jira)"), ("person", "Jane Doe (confluence)")]
NEW = [("organization", "Jira"), ("organization", "Confluence")]


@pytest.mark.parametrize("sql", [ALIAS, RENAME, RETYPE])
async def test_competitor_first_makes_apply_wait_and_skip(pg_db, tmp_path, sql):
    from vera_shared.graph.dupe_apply import apply_plan
    plan, first, _ = await _plan(pg_db)
    async with pg_db() as s:
        await s.execute(sa_text(sql), {"id": first})
        task = asyncio.create_task(apply_plan(plan, tmp_path / "r.json", cases={6}))
        await _until_blocked(pg_db)
    result = await asyncio.wait_for(task, WAIT_S)
    assert [x["action_id"] for x in result["skipped"]] == [1]
    rows = await _rows(pg_db)
    assert rows[0] != NEW[0] and rows[0][0] != "organization" and rows[1] == NEW[1]


@pytest.mark.parametrize("sql", [ALIAS, RENAME, RETYPE])
async def test_competitor_after_lock_waits_for_commit(pg_db, sql):
    from vera_shared.graph.reclassify import reclassify
    plan, first, _ = await _plan(pg_db)
    async with pg_db() as s:
        await reclassify(s, plan["actions"][0])
        task = asyncio.create_task(_run(pg_db, sql, first))
        await _until_blocked(pg_db)
        assert not task.done()
        assert await _aliases(pg_db, first) == 1
    await asyncio.wait_for(task, WAIT_S)
    kind, name = (await _rows(pg_db))[0]
    assert (kind, name) == {ALIAS: NEW[0], RENAME: ("organization", "Jane Doe"),
                            RETYPE: ("bot", "Jira")}[sql]


async def test_existing_alias_cannot_be_removed_under_the_lock(pg_db):
    from vera_shared.graph.reclassify import reclassify
    plan, first, _ = await _plan(pg_db)
    async with pg_db() as s:
        await reclassify(s, plan["actions"][0])
        with pytest.raises(DBAPIError, match="lock"):
            async with pg_db() as other:
                await other.execute(sa_text("SET LOCAL lock_timeout = '200ms'"))
                await other.execute(sa_text("DELETE FROM entity_aliases WHERE entity_id = :id"),
                                    {"id": first})


async def test_weaker_lock_would_let_the_alias_in(pg_db):
    """Почему не `FOR NO KEY UPDATE`: вставка алиаса под ним проходит сразу."""
    _, first, _ = await _plan(pg_db)
    async with pg_db() as s:
        await s.execute(sa_text("SELECT 1 FROM entities WHERE id = :id FOR NO KEY UPDATE"),
                        {"id": first})
        await asyncio.wait_for(_run(pg_db, ALIAS, first), WAIT_S)
        assert await _aliases(pg_db, first) == 2


def _fail_write(monkeypatch, number):
    """Обрыв на записи отчёта №`number` (запись до него уже на диске)."""
    from vera_shared.graph import dupe_apply
    real, calls = dupe_apply.write_json_atomic, []

    def flaky(path, data):
        calls.append(1)
        if len(calls) == number:
            raise RuntimeError("обрыв")
        real(path, data)

    monkeypatch.setattr(dupe_apply, "write_json_atomic", flaky)
    return lambda: monkeypatch.setattr(dupe_apply, "write_json_atomic", real)


# записи отчёта: 1 — пустой, 2/3 — намерение и готово первого, 4/5 — второго
@pytest.mark.parametrize(("number", "state"), [
    (2, OLD), (3, [NEW[0], OLD[1]]), (4, [NEW[0], OLD[1]]), (5, NEW)])
async def test_interrupted_apply_can_be_finished_and_undone(
        pg_db, tmp_path, monkeypatch, number, state):
    from vera_shared.graph.dupe_apply import apply_plan, undo_report
    plan, *_ = await _plan(pg_db)
    restore = _fail_write(monkeypatch, number)
    with pytest.raises(RuntimeError):
        await apply_plan(plan, tmp_path / "1.json", cases={6})
    restore()
    assert await _rows(pg_db) == state

    again = await apply_plan(plan, tmp_path / "2.json", cases={6})
    assert len(again["skipped"]) == state.count(NEW[0]) + state.count(NEW[1])
    assert await _rows(pg_db) == NEW
    await undo_report(tmp_path / "2.json")
    await undo_report(tmp_path / "1.json")
    assert await _rows(pg_db) == OLD


async def test_failed_commit_leaves_intent_that_undo_ignores(pg_db, tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    from vera_shared.graph.dupe_apply import apply_plan, undo_report
    plan, *_ = await _plan(pg_db)

    async def broken(self):
        raise RuntimeError("обрыв")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", broken)
        with pytest.raises(RuntimeError):
            await apply_plan(plan, tmp_path / "r.json", cases={6})
    entry = json.loads((tmp_path / "r.json").read_text("utf-8"))["entries"][0]
    assert entry["status"] == "intent"
    assert await _rows(pg_db) == OLD
    assert await undo_report(tmp_path / "r.json") == 0
    assert await _rows(pg_db) == OLD


async def test_interrupted_undo_is_finished_by_rerun(pg_db, tmp_path, monkeypatch):
    from vera_shared.graph.dupe_apply import apply_plan, undo_report
    plan, first, _ = await _plan(pg_db)
    report = tmp_path / "r.json"
    await apply_plan(plan, report, cases={6})
    restore = _fail_write(monkeypatch, 1)
    with pytest.raises(RuntimeError):
        await undo_report(report)
    restore()
    # второй ящик уже возвращён, отметка об этом в отчёт не попала
    assert await _rows(pg_db) == [NEW[0], OLD[1]]
    assert await undo_report(report) == 1
    assert await _rows(pg_db) == OLD
    assert await undo_report(report) == 0


async def test_undo_waits_for_a_competing_edit_and_keeps_it(pg_db, tmp_path):
    from vera_shared.graph.dupe_apply import apply_plan, undo_report
    plan, first, _ = await _plan(pg_db)
    report = tmp_path / "r.json"
    await apply_plan(plan, report, cases={6})
    async with pg_db() as s:
        await s.execute(sa_text(RENAME), {"id": first})
        task = asyncio.create_task(undo_report(report))
        await _until_blocked(pg_db)
    assert await asyncio.wait_for(task, WAIT_S) == 1
    assert await _rows(pg_db) == [("organization", "Jane Doe"), OLD[1]]
    assert json.loads(report.read_text("utf-8"))["entries"][0]["conflict"]
