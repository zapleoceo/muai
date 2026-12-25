"""MCP на живом Postgres: роль vera_ro, транзакция READ ONLY, скрытое в поиске.

Юнит-тесты на SQLite проверяют разбор запроса, но не права и не транзакцию:
роли, GRANT и SET TRANSACTION существуют только в Postgres. Миграция 037
накатывается настоящая, как на проде.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
RO_PASSWORD = "ro-test-password"
MIGRATION = Path(__file__).resolve().parents[2] / "infra" / "migrations" / "037_mcp_ro_role.sql"

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)


async def _apply_ro_role(engine) -> str:
    """Накатывает настоящую миграцию 037 и возвращает URL роли vera_ro."""
    import asyncpg

    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now(), "
            "note text)"))
    # asyncpg.execute по simple-протоколу принимает файл целиком (BEGIN … COMMIT)
    dsn = make_url(TEST_DB_URL).set(drivername="postgresql").render_as_string(
        hide_password=False)
    raw = await asyncpg.connect(dsn)
    try:
        await raw.execute(MIGRATION.read_text(encoding="utf-8"))
        await raw.execute(f"ALTER ROLE vera_ro PASSWORD '{RO_PASSWORD}'")
    finally:
        await raw.close()
    url = make_url(TEST_DB_URL).set(username="vera_ro", password=RO_PASSWORD)
    return url.render_as_string(hide_password=False)


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_mcp.ro_engine import forget_ro_engine
    from vera_shared.db import (  # noqa: F401
        models,
        models_graph,
        models_mcp,
        models_pair_roles,
        models_sources,
    )
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    monkeypatch.setenv("MCP_RO_DATABASE_URL", await _apply_ro_role(engine))
    yield get_session
    await forget_ro_engine()
    await close_engine()


class _Ctx:
    request_context = type("R", (), {"request": type("Q", (), {
        "scope": {"mcp_client": "test"}})()})()


async def _seed(status: str = "done") -> int:
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    async with get_session() as s:
        row = EventRow(source="gmail", source_event_id="s1", content_text="quarterly budget",
                       occurred_at=utc_naive_now(), triage_status=status,
                       metadata_={"from": "Bob <bob@example.com>"})
        s.add(row)
        await s.flush()
        return row.id


# ─── sql_query под ролью vera_ro ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_select_runs_and_json_operators_work(pg_db):
    from vera_mcp.sql_guard import run_readonly

    await _seed()
    out = await run_readonly(
        "SELECT metadata->>'from' AS sender, count(*) FILTER (WHERE true) AS n "
        "FROM events GROUP BY 1")
    assert out["columns"] == ["sender", "n"]
    assert out["rows"] == [["Bob <bob@example.com>", 1]]


@pytest.mark.asyncio
async def test_query_runs_in_a_read_only_transaction_as_a_non_superuser(pg_db):
    from vera_mcp.sql_guard import run_readonly

    out = await run_readonly(
        "SELECT current_setting('transaction_read_only') AS ro, current_user AS who, "
        "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS su")
    assert out["rows"] == [["on", "vera_ro", False]]


BYPASSES = [
    # опасный SQL спрятан в литерале — разбор текста его не видит
    "SELECT query_to_xml('update events set content_text = ''pwned''', true, false, '')",
    "SELECT query_to_xml('select pg_read_file(''/etc/passwd'')', true, false, '')",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT rolpassword FROM pg_authid",
    "SELECT * FROM gmail_accounts",
    "SELECT * FROM telegram_sessions",
    "SELECT * FROM app_control",
    "SELECT * FROM slack_auth",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", BYPASSES)
async def test_database_refuses_even_when_the_parser_is_bypassed(pg_db, monkeypatch, sql):
    """Главный барьер — права роли, а не разбор: отключаем разбор и убеждаемся."""
    from vera_mcp import sql_guard

    await _seed()
    monkeypatch.setattr(sql_guard, "validate_sql", lambda s: s)
    # Postgres отказывает разными словами: UPDATE внутри query_to_xml режется
    # ещё до проверки прав («not allowed in a non-volatile function»). Важен
    # отказ и неизменённые данные ниже, а не формулировка.
    with pytest.raises(Exception, match="permission denied|read-only|must be|not allowed"):
        await sql_guard.run_readonly(sql)
    async with pg_db() as s:
        content = (await s.execute(text("SELECT content_text FROM events"))).scalar_one()
    assert content == "quarterly budget"


# разбор их пропускает: отказывает сама база
REFUSED_BY_DATABASE = [
    "SELECT * INTO newtable FROM events",
    "SELECT * FROM events FOR UPDATE",
    "SELECT * FROM events FOR SHARE",
    "WITH d AS (DELETE FROM events RETURNING id) SELECT * FROM d",
    "WITH d AS (UPDATE events SET importance = 1 RETURNING id) SELECT id FROM d",
    "SELECT nextval('events_id_seq')",
    "SELECT setval('events_id_seq', 1)",
    "SELECT pg_read_binary_file('/etc/passwd')",
    "SELECT * FROM pg_ls_dir('/')",
    "SELECT * FROM pg_stat_file('/etc/passwd')",
    "SELECT lo_import('/etc/passwd')",
    "SELECT lo_export(1, '/tmp/x')",
    "SELECT lo_get(1)",
    "SELECT * FROM dblink('dbname=vera', 'select 1') AS t(a int)",
    "SELECT pg_reload_conf()",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", REFUSED_BY_DATABASE)
async def test_database_refuses_what_the_parser_no_longer_looks_for(pg_db, sql):
    from sqlalchemy.exc import DBAPIError
    from vera_mcp.sql_guard import run_readonly

    await _seed()
    with pytest.raises(DBAPIError):
        await run_readonly(sql)
    async with pg_db() as s:
        assert (await s.execute(text("SELECT count(*) FROM events"))).scalar_one() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", ["COMMIT", "SELECT 1; COMMIT", "SELECT 1) AS q; COMMIT; SELECT (1",
                                 "SELECT set_config('transaction_read_only', 'off', false)",
                                 "SELECT set_config('role', 'vera', false)",
                                 "SELECT set_config('session_authorization', 'vera', false)"])
async def test_transaction_and_role_cannot_be_left_even_without_the_parser(pg_db, monkeypatch, sql):
    from sqlalchemy.exc import DBAPIError
    from vera_mcp import sql_guard

    monkeypatch.setattr(sql_guard, "validate_sql", lambda s: s)
    with pytest.raises(DBAPIError):
        await sql_guard.run_readonly(sql)


@pytest.mark.asyncio
async def test_notification_never_leaves_the_rolled_back_call(pg_db):
    import asyncpg
    from vera_mcp.sql_guard import run_readonly

    heard = []
    dsn = make_url(TEST_DB_URL).set(drivername="postgresql").render_as_string(hide_password=False)
    listener = await asyncpg.connect(dsn)
    try:
        await listener.add_listener("probe", lambda *args: heard.append(args[-1]))
        await run_readonly("SELECT pg_notify('probe', 'from sql_query')")
        await listener.execute("NOTIFY probe, 'last'")
        for _ in range(50):
            if heard:
                break
            await asyncio.sleep(0.1)
    finally:
        await listener.close()
    assert heard == ["last"]


@pytest.mark.asyncio
async def test_session_state_does_not_reach_the_next_call(pg_db, monkeypatch):
    from vera_mcp import sql_guard

    read = ("SELECT pg_backend_pid(), current_setting('application_name'), "
            "(SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = 42)")
    monkeypatch.setattr(sql_guard, "validate_sql", lambda s: s)
    first = (await sql_guard.run_readonly(
        "SELECT pg_backend_pid(), set_config('application_name', 'left', false), pg_advisory_lock(42)::text"))["rows"][0]
    second = (await sql_guard.run_readonly(read))["rows"][0]
    assert second[0] != first[0] and second[1] != "left" and second[2] == 0


@pytest.mark.asyncio
async def test_more_calls_than_the_role_may_connect_all_get_an_answer(pg_db):
    from vera_mcp.ro_engine import MAX_CONNECTIONS
    from vera_mcp.sql_guard import run_readonly

    limit = await run_readonly("SELECT rolconnlimit FROM pg_roles WHERE rolname = current_user")
    assert limit["rows"] == [[MAX_CONNECTIONS]]
    answers = await asyncio.gather(*(run_readonly(f"SELECT {n}, pg_sleep(0.1)::text") for n in range(20)))
    assert [a["rows"][0][0] for a in answers] == list(range(20))


REFUSALS = [
    ("SELECT FROM WHERE", "syntax_error", "42601"),
    ("SELECT * FROM no_such_table", "undefined_table", "42P01"),
    ("SELECT no_such_column FROM events", "undefined_column", "42703"),
    ("SELECT * FROM telegram_sessions", "permission_denied", "42501"),
    ("SELECT 'x'::int", "data_error", "22P02"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sql", "code", "state"), REFUSALS)
async def test_sql_query_tool_names_the_reason_without_database_text(pg_db, sql, code, state):
    """Настоящий драйвер и настоящая роль: клиент получает код и SQLSTATE, не текст базы."""
    from mcp.server.mcpserver.exceptions import ToolError
    from vera_mcp.read_tools import sql_query

    await _seed()
    with pytest.raises(ToolError) as caught:
        await sql_query(sql)
    text_seen = str(caught.value)
    assert text_seen.startswith(f"{code}: ")
    assert text_seen.endswith(f"(SQLSTATE {state})")
    for internal in ("no_such", "telegram_sessions", "vera_ro", "LINE", "relation"):
        assert internal not in text_seen


@pytest.mark.asyncio
async def test_sql_query_tool_reports_a_timeout(pg_db, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError
    from vera_mcp import sql_guard
    from vera_mcp.read_tools import sql_query

    monkeypatch.setattr(sql_guard, "STATEMENT_TIMEOUT_MS", 200)
    with pytest.raises(ToolError, match=r"^timeout: .*\(SQLSTATE 57014\)$"):
        await sql_query("SELECT pg_sleep(5)")


@pytest.mark.asyncio
async def test_other_sessions_queries_are_hidden(pg_db):
    from vera_mcp.sql_guard import run_readonly

    out = await run_readonly(
        "SELECT query FROM pg_stat_activity WHERE usename = 'vera' AND query <> ''")
    assert all(row[0] == "<insufficient privilege>" for row in out["rows"])


@pytest.mark.asyncio
async def test_secret_tables_are_not_granted_but_content_tables_are(pg_db):
    from vera_mcp.sql_guard import run_readonly

    out = await run_readonly(
        "SELECT table_name FROM information_schema.role_table_grants "
        "WHERE grantee = 'vera_ro' AND privilege_type = 'SELECT' ORDER BY 1", max_rows=100)
    granted = {row[0] for row in out["rows"]}
    assert {"events", "entities", "relationships", "mcp_audit"} <= granted
    assert not granted & {"gmail_accounts", "telegram_sessions", "instagram_sessions",
                          "slack_auth", "app_control", "trello_boards", "api_tokens"}


@pytest.mark.asyncio
async def test_refuses_without_url_or_with_a_superuser_url(pg_db, monkeypatch):
    from vera_mcp.ro_engine import ReadOnlyUnavailable, forget_ro_engine
    from vera_mcp.sql_guard import run_readonly

    await forget_ro_engine()
    monkeypatch.delenv("MCP_RO_DATABASE_URL")
    with pytest.raises(ReadOnlyUnavailable, match="not set"):
        await run_readonly("SELECT 1")
    monkeypatch.setenv("MCP_RO_DATABASE_URL", TEST_DB_URL)     # роль vera — суперпользователь
    with pytest.raises(ReadOnlyUnavailable, match="superuser"):
        await run_readonly("SELECT 1")


@pytest.mark.asyncio
async def test_migration_is_idempotent(pg_db):
    from vera_mcp.ro_engine import forget_ro_engine
    from vera_shared.db.engine import init_engine

    await _apply_ro_role(await init_engine())
    await forget_ro_engine()
    from vera_mcp.sql_guard import run_readonly

    assert (await run_readonly("SELECT 1"))["rows"] == [[1]]


@pytest.mark.asyncio
async def test_statement_timeout_cuts_a_slow_query(pg_db, monkeypatch):
    from vera_mcp import sql_guard

    monkeypatch.setattr(sql_guard, "STATEMENT_TIMEOUT_MS", 200)
    with pytest.raises(Exception, match="statement timeout"):
        await sql_guard.run_readonly("SELECT pg_sleep(5)")


@pytest.mark.asyncio
async def test_row_cap_applies_in_the_database(pg_db):
    from vera_mcp.sql_guard import run_readonly

    out = await run_readonly("SELECT g FROM generate_series(1, 2000) AS g", max_rows=10_000)
    assert out["row_count"] == 500 and out["truncated"] is True


# ─── скрытое, аудит, remember ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hidden_event_is_excluded_from_search_candidates(pg_db):
    """Скрытое событие не попадает ни в FTS-ветку, ни в «последние», ни в ветку времени."""
    from brain_search import retrieval
    from vera_mcp import write_tools
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    event_id = await _seed()
    now = utc_naive_now()
    async with get_session() as s:
        s.add(EventRow(source="gmail", source_event_id="s2", content_text="quarterly report",
                       occurred_at=now, triage_status="done"))

    async def ids():
        found = await retrieval.fetch_candidates(
            ts_query="quarterly:*", acc_words=[], time_range=None, project=None,
            q_vec=None, limit=50)
        return {r[0] for r in found.rows}

    assert event_id in await ids()
    from vera_shared.journal import proposals
    await proposals.approve((await write_tools.hide_event(event_id, _Ctx()))["proposal_id"])
    assert event_id not in await ids()
    window = (now - timedelta(days=1), now + timedelta(days=1))
    found = await retrieval.fetch_candidates(
        ts_query="", acc_words=[], time_range=window, project=None, q_vec=None, limit=50)
    assert event_id not in {r[0] for r in found.rows}
    await write_tools.unhide_event(event_id, _Ctx())
    assert event_id in await ids()


@pytest.mark.asyncio
async def test_audit_and_undo_round_trip_on_postgres(pg_db):
    from vera_mcp import write_tools
    from vera_mcp.read_tools import get_event

    event_id = await _seed()
    edited = await write_tools.update_event(event_id, _Ctx(), content_text="changed",
                                            metadata={"k": "v"})
    await write_tools.undo(edited["audit_id"], _Ctx())
    got = await get_event(event_id)
    assert got["content_text"] == "quarterly budget"
    assert got["metadata"] == {"from": "Bob <bob@example.com>"}


@pytest.mark.asyncio
async def test_remember_is_atomic_with_its_audit_row(pg_db, monkeypatch):
    from vera_mcp import write_tools
    from vera_shared.memory import neighbour

    async def no_embed(_t):
        return []

    monkeypatch.setattr(neighbour, "embed", no_embed)
    res = await write_tools.remember("a durable fact", _Ctx())
    assert res["audit_id"] and res["deduped"] is False
    dup = await write_tools.remember("a durable fact", _Ctx())
    assert dup["audit_id"] is None and dup["dedup_reason"] == "exact"

    async def boom(*_a, **_k):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(write_tools.audit, "record", boom)
    with pytest.raises(RuntimeError):
        await write_tools.remember("another fact", _Ctx())
    async with pg_db() as s:
        n = (await s.execute(text(
            "SELECT count(*) FROM events WHERE content_text = 'another fact'"))).scalar_one()
    assert n == 0, "событие осталось без записи журнала"


@pytest.mark.asyncio
async def test_row_lock_serialises_concurrent_edits(pg_db):
    """FOR UPDATE реально берётся: вторая правка ждёт первую, а не затирает её."""
    import asyncio

    from vera_shared.db.engine import get_session
    from vera_shared.events import edit

    event_id = await _seed()
    order: list[str] = []

    async def first():
        async with get_session() as s:
            await edit.update_event(s, event_id, metadata_patch={"a": 1})
            order.append("first-locked")
            await asyncio.sleep(0.5)
            order.append("first-commit")

    async def second():
        await asyncio.sleep(0.1)
        async with get_session() as s:
            await edit.update_event(s, event_id, metadata_patch={"b": 2})
            order.append("second-done")

    await asyncio.gather(first(), second())
    assert order == ["first-locked", "first-commit", "second-done"]
    async with get_session() as s:
        row = await edit.load_row(s, event_id)
        assert row.metadata_ == {"from": "Bob <bob@example.com>", "a": 1, "b": 2}


def _memory_models_on(monkeypatch):
    monkeypatch.setenv("MEMORY_MODELS", "on")
    monkeypatch.setenv("AGENT_QUEUES", "agent.memory")


@pytest.mark.asyncio
async def test_remember_fact_inserts_dedups_exactly_and_semantically(pg_db, monkeypatch):
    """Общая запись факта на настоящем ON CONFLICT: новое, точный и смысловой дубль."""
    from vera_shared.db.engine import get_session
    from vera_shared.memory import judge, neighbour
    from vera_shared.memory import remember as rem

    async def fake_embed(_text):
        return [[1.0, 0.0, 0.0]]

    async def same(_new, _old):
        return True

    monkeypatch.setattr(neighbour, "embed", fake_embed)
    monkeypatch.setattr(judge, "same_fact", same)
    _memory_models_on(monkeypatch)
    first = await rem.remember_fact("Дима выбрал вариант A", "decision", "ctx", ["t"])
    assert first.deduped is False and first.event_id

    exact = await rem.remember_fact("  Дима выбрал вариант A  ")
    assert (exact.deduped, exact.dedup_reason, exact.event_id) == (True, "exact", first.event_id)

    # вектор первого факта уже записан самой remember_fact (закрывает «слепое окно»);
    # похожий факт обновляет ту же запись, а не копит рядом вторую
    near = await rem.remember_fact("Дима остановился на варианте A")
    assert near.dedup_reason == "updated" and near.event_id == first.event_id
    assert near.before["content_text"] == "Дима выбрал вариант A"
    async with get_session() as s:
        rows = (await s.execute(text(
            "SELECT id, content_text FROM events WHERE source = 'claude'"))).all()
    assert [(r[0], r[1]) for r in rows] == [(first.event_id, "Дима остановился на варианте A")]


@pytest.mark.asyncio
async def test_remember_dedups_against_old_and_agent_facts(pg_db, monkeypatch):
    """Без срока давности: факт месячной давности и подтверждённый факт агента
    тоже находятся; скрытый факт агента видимую запись не подменяет."""
    from vera_shared.db.engine import get_session
    from vera_shared.memory import judge, neighbour
    from vera_shared.memory import remember as rem

    async def fake_embed(_text):
        return [[1.0, 0.0, 0.0]]

    async def same(_new, _old):
        return True

    monkeypatch.setattr(neighbour, "embed", fake_embed)
    monkeypatch.setattr(judge, "same_fact", same)
    _memory_models_on(monkeypatch)
    old = await rem.remember_fact("Виза Димы до марта")
    async with get_session() as s:
        await s.execute(text(
            "UPDATE events SET received_at = now() - interval '60 days' WHERE id = :i"),
            {"i": old.event_id})
    hidden = await rem.remember_fact("Виза Димы до апреля", trusted=False)
    assert hidden.hidden and hidden.event_id != old.event_id
    updated = await rem.remember_fact("Виза Димы продлена до мая")
    assert updated.dedup_reason == "updated" and updated.event_id == old.event_id
    again = await rem.remember_fact("Виза Димы до апреля", trusted=False)
    assert again.dedup_reason == "exact" and again.event_id == hidden.event_id


@pytest.mark.asyncio
async def test_mcp_remember_update_is_undone_to_the_previous_text(pg_db, monkeypatch):
    from vera_mcp import write_tools
    from vera_shared.memory import judge, neighbour

    async def fake_embed(_text):
        return [[1.0, 0.0, 0.0]]

    async def same(_new, _old):
        return True

    monkeypatch.setattr(neighbour, "embed", fake_embed)
    monkeypatch.setattr(judge, "same_fact", same)
    _memory_models_on(monkeypatch)
    first = await write_tools.remember("Офис на Бали в Чангу", _Ctx())
    moved = await write_tools.remember("Офис на Бали переехал в Убуд", _Ctx())
    assert moved["dedup_reason"] == "updated" and moved["event_id"] == first["event_id"]
    await write_tools.undo(moved["audit_id"], _Ctx())
    async with pg_db() as s:
        current = (await s.execute(text("SELECT content_text FROM events WHERE id = :i"),
                                   {"i": first["event_id"]})).scalar_one()
    assert current == "Офис на Бали в Чангу"


@pytest.fixture
def every_fact_is_same(monkeypatch):
    """Любой новый факт похож на прежний, и сверка подтверждает: это тот же факт."""
    from vera_shared.memory import judge, neighbour
    from vera_shared.memory import remember as rem

    async def fake_embed(_text):
        return [[1.0, 0.0, 0.0]]

    async def same(_new, _old):
        return True

    monkeypatch.setattr(neighbour, "embed", fake_embed)
    monkeypatch.setattr(judge, "same_fact", same)
    _memory_models_on(monkeypatch)
    return rem


async def _texts(session_factory, source: str) -> list[str]:
    async with session_factory() as s:
        rows = await s.execute(text(
            "SELECT content_text FROM events WHERE source = :s ORDER BY id"), {"s": source})
        return [r[0] for r in rows]


@pytest.mark.asyncio
async def test_fact_changed_back_to_the_old_text_is_not_lost(pg_db, every_fact_is_same):
    """A → B → A: ключ строки остался от A, но в ней уже B — это не повтор."""
    rem = every_fact_is_same
    first = await rem.remember_fact("Дима живёт в Чангу")
    await rem.remember_fact("Дима живёт в Убуде")
    back = await rem.remember_fact("Дима живёт в Чангу")
    assert (back.event_id, back.dedup_reason) == (first.event_id, "updated")
    assert await _texts(pg_db, "claude") == ["Дима живёт в Чангу"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("trusted", "source"), [(True, "claude"), (False, "vera_memory")])
async def test_key_taken_by_an_edited_row_does_not_drop_the_fact(
        pg_db, monkeypatch, trusted, source):
    from vera_shared.memory import neighbour
    from vera_shared.memory import remember as rem

    async def no_embed(_text):
        return []

    monkeypatch.setattr(neighbour, "embed", no_embed)
    first = await rem.remember_fact("виза до марта", trusted=trusted)
    async with pg_db() as s:
        await s.execute(text("UPDATE events SET content_text = 'виза до мая' WHERE id = :i"),
                        {"i": first.event_id})
        await s.commit()
    again = await rem.remember_fact("виза до марта", trusted=trusted)
    assert again.event_id not in (None, first.event_id) and not again.deduped
    assert await _texts(pg_db, source) == ["виза до мая", "виза до марта"]


@pytest.mark.asyncio
async def test_gateway_remember_is_journaled_and_undone(pg_db, every_fact_is_same, monkeypatch):
    from gateway import claude
    from vera_mcp import write_tools

    monkeypatch.setattr(claude, "check_internal_secret", lambda _secret: None)
    first = await claude.remember(claude.RememberRequest(text="Офис в Чангу"))
    moved = await claude.remember(claude.RememberRequest(text="Офис в Убуде"))
    same = await claude.remember(claude.RememberRequest(text="Офис в Убуде"))
    assert first.audit_id and moved.audit_id and same.audit_id is None
    async with pg_db() as s:
        rows = (await s.execute(text(
            "SELECT client, tool, target_id FROM mcp_audit ORDER BY id"))).all()
    assert [tuple(r) for r in rows] == [("gateway", "remember", first.event_id),
                                        ("gateway", "update_event", first.event_id)]
    await write_tools.undo(moved.audit_id, _Ctx())
    assert await _texts(pg_db, "claude") == ["Офис в Чангу"]


async def _audit(session_factory) -> list[tuple]:
    async with session_factory() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT id, tool, target_id FROM mcp_audit ORDER BY id"))).all()]


def _journal(fact: str, client: str = "claude"):
    from vera_shared.memory.journal import FactJournal
    return FactJournal(client, {"text": fact})


@pytest.mark.asyncio
@pytest.mark.parametrize("key_taken", [False, True])
async def test_parallel_same_fact_is_written_and_journaled_once(pg_db, monkeypatch, key_taken):
    """Обе записи проходят первую сверку до того, как любая начнёт вставку."""
    from vera_shared.memory import remember as rem

    fact = "виза до марта"
    barrier = asyncio.Barrier(2)

    async def both_checked(*_args):
        await asyncio.wait_for(barrier.wait(), 10)
        return None, None

    if key_taken:
        monkeypatch.setattr(rem, "find_neighbour", AsyncMock(return_value=(None, None)))
        first = await rem.remember_fact(fact)
        async with pg_db() as s:
            await s.execute(text("UPDATE events SET content_text = 'виза до мая' WHERE id = :i"),
                            {"i": first.event_id})
            await s.commit()
    monkeypatch.setattr(rem, "find_neighbour", both_checked)
    outcomes = await asyncio.gather(*(
        rem.remember_fact(fact, on_written=_journal(fact)) for _ in range(2)))
    assert sorted(o.deduped for o in outcomes) == [False, True]
    assert outcomes[0].event_id == outcomes[1].event_id
    assert (await _texts(pg_db, "claude")).count(fact) == 1
    assert len(await _audit(pg_db)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content_text = 'правка владельца'",
                                    "triage_status = 'hidden'", "account = 'someone'",
                                    "source = 'notes'"])
async def test_owner_change_during_the_model_check_is_kept(pg_db, every_fact_is_same,
                                                           monkeypatch, change):
    from vera_shared.memory import judge

    rem = every_fact_is_same
    first = await rem.remember_fact("Офис в Чангу")

    async def owner_edits_meanwhile(_new, _old):
        async with pg_db() as s:
            await s.execute(text(f"UPDATE events SET {change} WHERE id = :i"),
                            {"i": first.event_id})
            await s.commit()
        return True

    monkeypatch.setattr(judge, "same_fact", owner_edits_meanwhile)
    new = await rem.remember_fact("Офис в Убуде")
    assert new.event_id != first.event_id and not new.deduped
    kept = "правка владельца" if "content_text" in change else "Офис в Чангу"
    texts = await _texts(pg_db, "notes") + await _texts(pg_db, "claude")
    assert texts == [kept, "Офис в Убуде"]


@pytest.mark.asyncio
async def test_revived_fact_is_undone_only_while_nobody_changed_it(pg_db, every_fact_is_same):
    from vera_mcp import write_tools
    from vera_shared.journal.undo import UndoRefused, undo_entry

    rem = every_fact_is_same
    fact = "Офис в Чангу"
    event_id = (await rem.remember_fact(fact)).event_id

    async def hide_and_revive():
        async with pg_db() as s:
            await s.execute(text(
                "UPDATE events SET triage_status = 'hidden', triage_metadata = "
                "'{\"hidden_prev_status\": \"done\"}' WHERE id = :i"), {"i": event_id})
            await s.commit()
        journal = _journal(fact)
        outcome = await rem.remember_fact(fact, on_written=journal)
        assert outcome.unhidden and outcome.event_id == event_id
        return journal.audit_id

    async def status():
        async with pg_db() as s:
            return (await s.execute(text("SELECT triage_status FROM events WHERE id = :i"),
                                    {"i": event_id})).scalar_one()

    await write_tools.undo(await hide_and_revive(), _Ctx())
    assert await status() == "hidden"
    audit_id = await hide_and_revive()
    assert (await _audit(pg_db))[-1][1] == "unhide_event"
    async with pg_db() as s:
        await s.execute(text("UPDATE events SET content_text = 'правка владельца' WHERE id = :i"),
                        {"i": event_id})
        await s.commit()
    with pytest.raises(UndoRefused):
        async with pg_db() as s:
            await undo_entry(s, audit_id, "claude", force=False)
    assert await status() == "done"


@pytest.mark.asyncio
async def test_rows_of_unknown_owner_are_neither_matched_nor_shown_to_the_model(
        pg_db, every_fact_is_same, monkeypatch):
    from vera_shared.memory import judge

    rem = every_fact_is_same
    seen = AsyncMock(return_value=True)
    monkeypatch.setattr(judge, "same_fact", seen)
    foreign = await rem.remember_fact("Офис в Чангу")
    async with pg_db() as s:
        await s.execute(text("UPDATE events SET account = 'someone' WHERE id = :i"),
                        {"i": foreign.event_id})
        await s.commit()
    similar = await rem.remember_fact("Офис в Убуде")
    seen.assert_not_awaited()
    same_text = await rem.remember_fact("Офис в Чангу", trusted=False)
    assert len({foreign.event_id, similar.event_id, same_text.event_id}) == 3
    assert await _texts(pg_db, "claude") == ["Офис в Чангу", "Офис в Убуде"]


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [None, "vera", "dima"])
async def test_confirmed_facts_of_the_owner_are_compared(pg_db, every_fact_is_same, account):
    rem = every_fact_is_same
    old = await rem.remember_fact("Офис в Чангу")
    async with pg_db() as s:
        await s.execute(text("UPDATE events SET source = 'vera_memory', account = :a, "
                             "triage_status = 'done' WHERE id = :i"),
                        {"a": account, "i": old.event_id})
        await s.commit()
    assert (await rem.remember_fact("Офис в Чангу")).dedup_reason == "exact"
    moved = await rem.remember_fact("Офис в Убуде")
    assert (moved.event_id, moved.dedup_reason) == (old.event_id, "updated")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["account = 'someone'", "content_text = 'другое'"])
async def test_row_changed_before_the_lock_is_not_revived(pg_db, change):
    from vera_shared.memory import remember as rem

    fact = "Офис в Чангу"
    async with pg_db() as s:
        event_id = (await s.execute(text(
            "INSERT INTO events (source, source_event_id, content_text, category, entity_hints, "
            "occurred_at, triage_status) VALUES ('claude', 'k', :t, 'fact', '[]', now(), 'hidden') "
            "RETURNING id"), {"t": fact})).scalar_one()
        await s.execute(text(f"UPDATE events SET {change} WHERE id = :i"), {"i": event_id})
        await s.commit()
    async with pg_db() as s:
        assert await rem._revive(s, event_id, fact, None) is None
        status = await s.execute(text("SELECT triage_status FROM events WHERE id = :i"),
                                 {"i": event_id})
        assert status.scalar_one() == "hidden"
