"""PostgreSQL: один чек — одна операция при гонке (миграция 110, D3).

Две соединения одновременно берут один чек: автосвязь и подтверждение владельца, либо два прогона.
Выигрывает ровно одно; проигравший получает конфликт (автосвязь → предложение)."""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import make_url
from vera_shared.finance import receipts

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/110_fin_tx_links_one_receipt.sql"
SCHEMA = "d3_race_test"


def _url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url.replace("postgresql+asyncpg:", "postgresql:")


def _pg(stmt) -> tuple[str, list[str]]:
    """Тот же SQL, что у продового кода, с позиционными параметрами asyncpg."""
    names: list[str] = []

    def repl(m: re.Match) -> str:
        if m.group(1) not in names:
            names.append(m.group(1))
        return f"${names.index(m.group(1)) + 1}"
    return re.sub(r":([a-z_]+)", repl, str(stmt)), names


async def _prepare(conn: asyncpg.Connection) -> None:
    await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}")
    await conn.execute(f"SET search_path TO {SCHEMA}")
    await conn.execute(
        "CREATE TABLE fin_tx_links (tx_id BIGINT NOT NULL, event_id BIGINT NOT NULL, kind VARCHAR(24) NOT NULL,"
        " confidence REAL, decided_by VARCHAR(64), created_at TIMESTAMP DEFAULT now(), PRIMARY KEY (tx_id, event_id))")
    sql = "\n".join(line for line in MIGRATION.read_text(encoding="utf8").splitlines() if not line.startswith("\\"))
    for _ in range(2):  # повторный накат идемпотентен
        await conn.execute(sql)


@pytest.mark.asyncio
async def test_two_concurrent_auto_links_one_wins_other_gets_review():
    url = _url()
    a = await asyncpg.connect(url)
    b = await asyncpg.connect(url)
    admin = await asyncpg.connect(url)
    try:
        await _prepare(admin)
        for c in (a, b):
            await c.execute(f"SET search_path TO {SCHEMA}")
        sql, names = _pg(receipts._PUT_AUTO)

        async def attempt(conn, tx_id: int, hold: asyncio.Event | None, release: asyncio.Event | None) -> str:
            params = {"tx": tx_id, "ev": 500, "conf": 1.0, "by": receipts.AUTO}
            async with conn.transaction():
                tag = await conn.execute(sql, *[params[n] for n in names])
                if hold:
                    hold.set()
                if release:
                    await asyncio.wait_for(release.wait(), 5)
            return tag

        started, go = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(attempt(a, 1, started, go))
        await started.wait()                       # первая транзакция вставила и ещё не зафиксирована
        second = asyncio.create_task(attempt(b, 2, None, None))   # вторая упирается в индекс
        await asyncio.sleep(0.3)
        go.set()
        tags = await asyncio.gather(first, second)
        assert sorted(t.split()[-1] for t in tags) == ["0", "1"], tags
        rows = await admin.fetch(f"SELECT tx_id FROM {SCHEMA}.fin_tx_links WHERE kind='receipt' AND event_id=500")
        assert len(rows) == 1
    finally:
        await admin.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        for c in (a, b, admin):
            await c.close()


@pytest.mark.asyncio
async def test_owner_confirm_cannot_take_receipt_already_linked():
    url = _url()
    conn = await asyncpg.connect(url)
    try:
        await _prepare(conn)
        await conn.execute("INSERT INTO fin_tx_links (tx_id, event_id, kind, decided_by) VALUES "
                           "(1, 500, 'receipt', 'd3:auto'), (2, 500, 'receipt_candidate', 'd3:review')")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute("UPDATE fin_tx_links SET kind='receipt', decided_by='owner' "
                               "WHERE tx_id = 2 AND event_id = 500")
        # предложения индексом не ограничены
        await conn.execute("INSERT INTO fin_tx_links (tx_id, event_id, kind, decided_by) "
                           "VALUES (3, 500, 'receipt_candidate', 'd3:review')")
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await conn.close()
