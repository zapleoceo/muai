"""Репетиция тени на базе боевого размера и синтетических текстах. Долгая, поэтому только с KNOWLEDGE_REHEARSAL=1.

Приём пишет отдельный процесс, проходы идут в цикле событий, как в brain-triage. Итог — строки REHEARSAL в выводе."""
from __future__ import annotations

import asyncio
import json
import os
import resource
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from knowledge_pg_kit import DOWN, DSN, UP, add_mailbox, knowledge_base, run_sql
from vera_shared.knowledge import journal
from vera_shared.knowledge.cleanup import drop_expired
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.stats import read_stats

pytestmark = [
    pytest.mark.skipif(not os.environ.get("KNOWLEDGE_REHEARSAL"), reason="Set KNOWLEDGE_REHEARSAL=1"),
    pytest.mark.asyncio,
]
ROWS = int(os.environ.get("KNOWLEDGE_REHEARSAL_ROWS", "600000"))
WRITER = Path(__file__).resolve().parents[1] / "knowledge_writer.py"
SEED = """
INSERT INTO events (source, source_event_id, account, category, content_text, entity_hints, metadata,
                    occurred_at, received_at, triage_status, importance)
SELECT CASE WHEN n % 3 = 0 THEN 'gmail' ELSE 'vera_chat' END, 'seed-' || n,
       CASE WHEN n % 3 = 0 THEN 'box@example.org' ELSE 'dima' END, 'generic',
       repeat(md5(n::text) || ' оплата ' || (n % 9973) || ' руб, встреча в 18:30. ', CASE WHEN n % 100 = 0 THEN 50 ELSE 9 END),
       '[]', jsonb_build_object('pad', repeat(md5((n + 1)::text), 12)),
       timestamp '2025-01-01' + n * interval '1 minute', timestamp '2025-01-01' + n * interval '1 minute',
       CASE WHEN n % 12 = 0 THEN 'hidden' ELSE 'done' END, n % 100
FROM generate_series(1, $1) AS n"""
BURST = ("INSERT INTO events (source, source_event_id, account, category, content_text, entity_hints, metadata,"
         " occurred_at, triage_status, importance) SELECT 'vera_chat', 'burst-' || n, 'dima', 'generic',"
         " repeat((n * 7919)::text || ' ', 1400), '[]', '{}', now()::timestamp, 'done', 40"
         " FROM generate_series(1, 400) AS n")


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


def _say(name: str, **values: Any) -> None:
    print("REHEARSAL", name, json.dumps(values, ensure_ascii=False, default=str), flush=True)


async def _writer(seconds: float, prefix: str) -> Any:
    return await asyncio.create_subprocess_exec(
        sys.executable, str(WRITER), DSN, str(seconds), prefix, stdout=asyncio.subprocess.PIPE)


async def _written(process: Any, name: str) -> dict[str, Any]:
    out, _ = await process.communicate()
    result = json.loads(out)
    _say(name, **result)
    return result


def _edge(values: list[float], share: float) -> float:
    return round(sorted(values)[int(len(values) * share)], 1)


async def test_shadow_on_a_base_of_production_size(db):
    await run_sql(db, DOWN)
    await add_mailbox(db)
    started = time.monotonic()
    await db.execute(SEED, ROWS, timeout=1200)
    await db.execute("VACUUM ANALYZE events", timeout=600)
    _say("seed", rows=ROWS, seconds=round(time.monotonic() - started),
         size=await db.fetchval("SELECT pg_size_pretty(pg_total_relation_size('events'))"))
    await _written(await _writer(5, "warm"), "warm")
    before = await _written(await _writer(25, "before"), "before")

    await run_sql(db, UP)
    quiet = await _written(await _writer(25, "off"), "journal_only")
    async with db.transaction():
        for line in await db.fetch("EXPLAIN (ANALYZE, BUFFERS) INSERT INTO events (source, source_event_id, account,"
                                   " category, content_text, entity_hints, metadata, occurred_at, triage_status)"
                                   " VALUES ('vera_chat', 'explain', 'dima', 'generic', 'x', '[]', '{}', now(), 'done')"):
            _say("explain", line=line[0])

    lag: list[float] = []
    passes: list[float] = []
    backlog: list[int] = []
    stop = asyncio.Event()

    async def probe() -> None:
        while not stop.is_set():
            at = time.perf_counter()
            await asyncio.sleep(0.01)
            lag.append((time.perf_counter() - at - 0.01) * 1000)

    async def shadow() -> None:
        while not stop.is_set():
            at = time.perf_counter()
            assert await run_pass(200) is not None
            passes.append((time.perf_counter() - at) * 1000)
            backlog.append(await db.fetchval("SELECT count(*) FROM knowledge_changes"))
            await asyncio.sleep(2)

    memory = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    process = await _writer(100, "shadow")
    tasks = [asyncio.create_task(probe()), asyncio.create_task(shadow())]
    await asyncio.sleep(40)
    await db_burst()
    during = await _written(process, "shadow")
    stop.set()
    await asyncio.gather(*tasks)
    grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    _say("loop", passes=len(passes), pass_p95=_edge(passes, .95), pass_max=round(max(passes)), lag_p95=_edge(lag, .95),
         lag_p99=_edge(lag, .99), lag_max=round(max(lag)), backlog_max=max(backlog), rss_before=memory, rss_max=grown)

    # Потеря 5 000 удалений: журнал не растёт быстрее, чем разбирается.
    known = [r[0] for r in await db.fetch(
        "SELECT event_row_id FROM knowledge_events WHERE event_row_id IS NOT NULL LIMIT 5000")]
    await db.execute("ALTER TABLE events DISABLE TRIGGER knowledge_event_removed")
    await db.execute("DELETE FROM events WHERE id = ANY($1::bigint[])", known, timeout=300)
    await db.execute("ALTER TABLE events ENABLE TRIGGER knowledge_event_removed")
    await db.execute("SELECT nextval('knowledge_change_losses')")
    sizes, times = [], []
    while (await read_stats()).recovering or not sizes:
        at = time.perf_counter()
        await run_pass(200)
        times.append((time.perf_counter() - at) * 1000)
        sizes.append(await db.fetchval("SELECT count(*) FROM knowledge_changes"))
        assert len(sizes) < 200
    _say("recovery", lost=len(known), passes=len(sizes), backlog_max=max(sizes), pass_max=round(max(times)))

    archive = []
    for _ in range(100):
        at = time.perf_counter()
        await run_pass(200)
        archive.append((time.perf_counter() - at) * 1000)
    stats = await read_stats()
    _say("archive", passes=100, p95=_edge(archive, .95), max=round(max(archive)), tables_mb=stats.size_mb,
         missed=stats.missed, losses=stats.losses)

    started = time.monotonic()
    await run_sql(db, DOWN)
    _say("rollback", seconds=round(time.monotonic() - started, 2))
    after = await _written(await _writer(25, "after"), "after")
    await run_sql(db, UP)

    for run in (before, quiet, during, after):
        assert not run["errors"]
    limit = max(before["p95"] * 1.2, before["p95"] + 5)
    assert quiet["p95"] <= limit and during["p95"] <= limit and after["p95"] <= limit
    assert max(passes) < 3000 and max(times) < 3000 and max(archive) < 3000
    assert max(backlog) <= 2000 and max(sizes) <= journal.REQUEUE_ROWS
    assert _edge(lag, .95) < 50 and max(lag) < 1000
    assert grown - memory < 60


async def test_cleanup_on_a_queue_of_production_size(db):
    """Две строки из пяти отсеяны и просрочены разом: хуже, чем бывает, когда срок выходит день за днём."""
    await db.execute("INSERT INTO knowledge_events (event_key, source, account, event_id, revision, seq)"
                     " SELECT md5(n::text), 'vera_chat', 'dima', 'seed-' || n, md5(n::text), 1"
                     " FROM generate_series(1, $1) AS n", ROWS, timeout=600)
    await db.execute("INSERT INTO knowledge_queue (queue_key, event_key, seq, revision, change, route, reason,"
                     " priority, status, created_at, updated_at) SELECT md5(n::text) || md5('q' || n), md5(n::text), 1,"
                     " md5(n::text), 'new', CASE WHEN n % 5 < 2 THEN 'drop' ELSE 'rules' END, 'kept', 100,"
                     " CASE WHEN n % 5 < 2 THEN 'skipped' ELSE 'pending' END, now()::timestamp, now()::timestamp"
                     " FROM generate_series(1, $1) AS n", ROWS, timeout=600)

    async def timed() -> tuple[int, float]:
        at = time.perf_counter()
        dropped = await drop_expired(200)
        return dropped, (time.perf_counter() - at) * 1000

    idle = []
    for _ in range(10):
        await db.execute("DELETE FROM knowledge_cursors WHERE name = 'cleanup'")
        dropped, took = await timed()
        assert dropped == 0
        idle.append(took)
    await db.execute("UPDATE knowledge_queue SET updated_at = updated_at - interval '15 days'"
                     " WHERE status = 'skipped'", timeout=600)
    await db.execute("DELETE FROM knowledge_cursors WHERE name = 'cleanup'")
    total, times = 0, []
    while True:
        dropped, took = await timed()
        total += dropped
        times.append(took)
        if dropped < 200:
            break
    _say("cleanup", rows=ROWS, idle_first=round(idle[0]), idle_max=round(max(idle)), dropped=total,
         portions=len(times), portion_p50=_edge(times, .5), portion_p95=_edge(times, .95),
         portion_max=round(max(times)),
         queue_mb=await db.fetchval("SELECT pg_total_relation_size('knowledge_queue') / 1048576"))
    assert total == sum(1 for n in range(1, ROWS + 1) if n % 5 < 2)
    assert max(idle) < 3000 and max(times) < 3000


async def db_burst() -> None:
    import asyncpg

    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(BURST)
    finally:
        await conn.close()
