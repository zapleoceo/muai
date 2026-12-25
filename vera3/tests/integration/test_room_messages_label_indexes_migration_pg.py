"""Миграция 146 на живом Postgres: на 50 тыс. сообщений запросы _exclusive_labels идут
по индексам без последовательного прохода и читают единицы строк; ответ тот же, что у
старого расчёта; накат повторяем, откат снимает индексы.

Число прочитанных строк есть в сводке предупреждений pytest — его и переносят в описание PR."""
from __future__ import annotations

import json
import os
import re
import warnings
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.room.session_labels import _exclusive_labels

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
DSN = URL.replace("+asyncpg", "")
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra" / "migrations"
UP = MIGRATIONS / "146_room_messages_label_indexes.sql"
DOWN = MIGRATIONS / "rollback" / "146_room_messages_label_indexes.down.sql"
INDEXES = {"ix_room_messages_agent_session", "ix_room_messages_session_agent"}
ROOM = "main"
TOTAL = 50_000
# 20 агентов по 2500 сообщений; у claude три метки, одна общая с codex, одна равна имени dot.
AGENTS = ["claude", "codex", "dot"] + [f"agent{i:02d}" for i in range(17)]

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def conn(pg_schema_reset):
    engine = create_async_engine(URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
    await engine.dispose()
    db = await asyncpg.connect(DSN)
    await db.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version text PRIMARY KEY, applied_at timestamptz DEFAULT now(), note text)")
    await _run(db, DOWN)  # reset_schema строит индексы из ORM; тест начинает как прод до 146
    yield db
    await db.close()


async def _run(db: asyncpg.Connection, path: Path) -> None:
    """По одной команде: CONCURRENTLY не идёт в общей транзакции."""
    sql = re.sub(r"^(--|\\).*$", "", path.read_text(encoding="utf-8"), flags=re.M)
    for statement in filter(None, (part.strip() for part in sql.split(";"))):
        await db.execute(statement)


async def _indexes(db: asyncpg.Connection) -> set[str]:
    return set(await _definitions(db))


async def _definitions(db: asyncpg.Connection) -> dict[str, str]:
    rows = await db.fetch("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'room_messages'")
    return {r["indexname"]: r["indexdef"] for r in rows if r["indexname"] in INDEXES}


async def _fill(db: asyncpg.Connection) -> None:
    """Каждый агент пишет из своих меток; у claude — laptop, общая shared и squat «dot»."""
    await db.execute("""
        INSERT INTO room_messages (room, message_id, from_agent, from_session, to_agent, status,
                                   body)
        SELECT $1, 'm' || g, a.names[1 + g % array_length(a.names, 1)],
               CASE WHEN g % 7 = 0 THEN NULL
                    WHEN a.names[1 + g % array_length(a.names, 1)] = 'claude'
                        THEN (ARRAY['laptop', 'shared', 'dot'])[1 + (g / 20) % 3]
                    WHEN a.names[1 + g % array_length(a.names, 1)] = 'codex' AND g % 3 = 0
                        THEN 'shared'
                    ELSE a.names[1 + g % array_length(a.names, 1)] || '-s' || (g / 20) % 4
               END,
               NULL, 'info', repeat('x', 200)
        FROM generate_series(1, $2) g, (SELECT $3::text[] AS names) a""", ROOM, TOTAL, AGENTS)
    await db.execute("VACUUM ANALYZE room_messages")


#: Имя индекса есть только у этих узлов: у Bitmap Heap Scan его нет.
BY_INDEX = {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}


def _scans(node: dict) -> Iterator[dict]:
    if node.get("Node Type", "").endswith("Scan"):
        yield node
    for child in node.get("Plans", []):
        yield from _scans(child)


def _read(scan: dict) -> int:
    """Строки, которые узел прочитал: отданные плюс отброшенные фильтром, на все проходы."""
    loops = scan.get("Actual Loops", 1)
    kept = scan.get("Actual Rows", 0) + scan.get("Rows Removed by Filter", 0)
    return int(kept * loops + scan.get("Rows Removed by Index Recheck", 0))


async def _profile(labels_fn, *args) -> tuple[set[str], list[dict]]:
    """Ответ функции и EXPLAIN ANALYZE каждого её запроса — те самые тексты и параметры."""
    engine = create_async_engine(URL)
    sent: list[tuple[str, object]] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, parameters, _context, _many):
        if not statement.startswith("EXPLAIN"):
            sent.append((statement, parameters))

    plans = []
    async with AsyncSession(engine) as s:
        got = await labels_fn(s, *args)
        for statement, parameters in list(sent):
            raw = (await s.connection()).exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters)
            value = (await raw).scalar()
            plan = (json.loads(value) if isinstance(value, str) else value)[0]["Plan"]
            plans.append({"sql": statement, "plan": plan,
                          "scans": [(n["Node Type"], n.get("Index Name")) for n in _scans(plan)],
                          # строки Bitmap Index Scan уже посчитаны в его Bitmap Heap Scan
                          "read": sum(_read(n) for n in _scans(plan) if n["Node Type"] != "Bitmap Index Scan")})
    await engine.dispose()
    return got, plans


async def _old_labels(s: AsyncSession, room: str, agent: str, reserved=()) -> set[str]:
    """Расчёт до ROOM-07 дословно — для сравнения ответа и числа прочитанных строк."""
    m = RoomMessageRow

    async def distinct(column, *where) -> list[str]:
        return (await s.execute(select(column).where(*where).distinct())).scalars().all()

    claimed = await distinct(m.from_session, m.room == room, m.from_agent == agent,
                             m.from_session.is_not(None))
    others = await distinct(m.from_session, m.room == room, m.from_agent != agent,
                            m.from_session.is_not(None))
    agents = await distinct(m.from_agent, m.room == room)
    taken = (set(agents) | set(reserved)) - {agent}
    return set(claimed) - set(others) - taken


def _report(title: str, plans: list[dict]) -> int:
    total = sum(p["read"] for p in plans)
    # Предупреждение, а не print: под xdist CI показывает только их.
    warnings.warn(f"{title}: запросов {len(plans)}, прочитано строк {total}", stacklevel=2)
    for p in plans:
        print(f"  {p['read']:>7}  {p['scans']}")
    return total


async def test_146_applies_twice_and_rolls_back(conn):
    assert await _indexes(conn) == set()
    await _run(conn, UP)
    await _run(conn, UP)  # повторный накат ничего не меняет
    assert await _indexes(conn) == INDEXES
    await _run(conn, DOWN)
    assert await _indexes(conn) == set()


async def test_orm_describes_the_same_indexes(conn, pg_schema_reset):
    await _run(conn, UP)
    migrated = await _definitions(conn)
    engine = create_async_engine(URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
    await engine.dispose()
    assert await _definitions(conn) == migrated and set(migrated) == INDEXES


@pytest.mark.parametrize("agent,reserved", [("claude", ("vera",)), ("codex", ()),
                                            ("agent05", ("watchdog",)), ("nobody", ())])
async def test_146_labels_read_by_index_on_50k_messages(conn, agent, reserved):
    await _fill(conn)
    old, old_plans = await _profile(_old_labels, ROOM, agent, reserved)  # как на master: без 146
    await _run(conn, UP)
    await conn.execute("ANALYZE room_messages")
    new, new_plans = await _profile(_exclusive_labels, ROOM, agent, reserved)
    assert new == old
    if agent == "claude":
        assert new == {"laptop"}  # shared — общая с codex, dot — имя агента
    before = _report(f"{agent}: master без 146", old_plans)
    after = _report(f"{agent}: ROOM-07 с 146", new_plans)
    for p in new_plans:
        assert all("Seq Scan" not in kind for kind, _ in p["scans"]), p["plan"]
        assert all(index in INDEXES for kind, index in p["scans"] if kind in BY_INDEX), p["plan"]
    # Старый читал всю комнату трижды; новый — строки своего агента, спорной метки и агента с именем метки.
    assert before >= 3 * TOTAL * 0.9
    assert after <= TOTAL // 5


async def test_146_an_agent_with_400_labels_takes_three_reads(conn):
    """На проде у одного агента сотни меток: запросов столько же, последовательных проходов нет."""
    await _fill(conn)
    await conn.execute("""
        INSERT INTO room_messages (room, message_id, from_agent, from_session, status, body)
        SELECT $1, 'busy' || g, 'busy', 'busy-s' || g % 400, 'info', repeat('x', 200)
        FROM generate_series(1, 2000) g""", ROOM)
    await conn.execute("""
        INSERT INTO room_messages (room, message_id, from_agent, from_session, status, body)
        VALUES ($1, 'taken', 'codex', 'busy-s7', 'info', 'x'), ($1, 'named', 'busy-s8', NULL, 'info', 'x')""", ROOM)
    await _run(conn, UP)
    await conn.execute("VACUUM ANALYZE room_messages")
    got, plans = await _profile(_exclusive_labels, ROOM, "busy", ("busy-s9",))
    _report("busy: 400 меток", plans)
    assert got == {f"busy-s{i}" for i in range(400)} - {"busy-s7", "busy-s8", "busy-s9"}
    assert len(plans) == 3
    assert all("Seq Scan" not in kind for p in plans for kind, _ in p["scans"])


async def test_without_146_old_reads_are_sequential(conn):
    """«До»: без индексов старый расчёт идёт последовательными проходами по комнате."""
    await _fill(conn)
    _, plans = await _profile(_old_labels, ROOM, "claude", ())
    assert any("Seq Scan" in kind for p in plans for kind, _ in p["scans"])
