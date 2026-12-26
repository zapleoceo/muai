"""PostgreSQL: циклы Пульта идут в одном процессе. Второй процесс настоящий, со своим соединением."""
from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from dashboard import loops_owner
from dashboard.loops import Spec, pause
from dashboard.loops_owner import APPLICATION, Owner
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine

CHILD = """
import asyncio, os, sys
sys.path[:0] = {path!r}
from dashboard.loops import Spec, pause
from dashboard.loops_owner import Owner
from vera_shared.db.engine import init_engine
async def loop():
    while True:
        print("tick", flush=True)
        await pause(0.05)
async def main():
    await init_engine(os.environ["TEST_DATABASE_URL"])
    owner = Owner(lambda: [Spec("x", loop)])
    print("ready", flush=True)
    await asyncio.sleep(60)
asyncio.run(main())
"""


@pytest_asyncio.fixture
async def db(monkeypatch) -> AsyncIterator[asyncpg.Connection]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    monkeypatch.setattr(loops_owner, "HANDOVER_S", 0.3)
    monkeypatch.setattr(loops_owner, "RETRY_S", 0.1)
    await close_engine()
    await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    yield conn
    await conn.close()
    await close_engine()


class Ticks:
    def __init__(self) -> None:
        self.count, self.starts, self.running = 0, 0, False

    async def loop(self) -> None:
        self.running = True
        self.starts += 1
        try:
            while True:
                self.count += 1
                await pause(0.02)
        finally:
            self.running = False


async def soon(check, seconds: float = 20) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_second_process_waits_and_takes_over_after_a_crash(db):
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", CHILD.format(path=sys.path), stdout=asyncio.subprocess.PIPE)
    mine = Ticks()
    try:
        async with asyncio.timeout(60):
            while (await child.stdout.readline()).strip() != b"tick":
                pass
        owner = Owner(lambda: [Spec("x", mine.loop)])
        await asyncio.sleep(1.5)
        assert mine.count == 0  # цикл идёт там
        child.kill()
        await child.wait()
        await soon(lambda: mine.count > 2)
        await owner.stop()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.asyncio
async def test_a_lost_connection_stops_the_loop_before_another_process_starts_it(db):
    first, second = Ticks(), Ticks()
    both = []
    a = Owner(lambda: [Spec("x", first.loop)])
    await soon(lambda: first.running)
    b = Owner(lambda: [Spec("x", second.loop)])
    await asyncio.sleep(0.5)
    assert not second.running
    assert await db.fetchval("SELECT count(*) FROM pg_stat_activity WHERE application_name = $1", APPLICATION) == 2

    async def watch() -> None:
        while True:
            both.append(first.running and second.running)
            await asyncio.sleep(0.005)

    watcher = asyncio.create_task(watch())
    await db.execute("SELECT pg_terminate_backend(l.pid) FROM pg_locks l WHERE l.locktype = 'advisory' AND l.granted "
                     "AND l.objid = $1::bigint::oid", loops_owner.LOCK_KEY)
    await soon(lambda: first.starts + second.starts == 2)
    await asyncio.sleep(0.5)
    assert not any(both)
    await a.stop()
    await b.stop()
    watcher.cancel()
    assert not first.running and not second.running
    # The server drops the lock when it notices the closed connection, a moment after stop().
    async with asyncio.timeout(20):
        while not await db.fetchval("SELECT pg_try_advisory_lock($1)", loops_owner.LOCK_KEY):
            await asyncio.sleep(0.02)
