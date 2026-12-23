"""Своя база Postgres на каждый процесс pytest-xdist.

Интеграционные тесты пересоздают схему, поэтому два процесса на одной базе мешают
друг другу. Процесс `gw0` получает `<база>_gw0` и подменяет `TEST_DATABASE_URL`
до импорта тестовых модулей. Без xdist или без адреса базы ничего не меняет.
"""
from __future__ import annotations

import asyncio
from collections.abc import MutableMapping

from sqlalchemy.engine import make_url


def worker_database_url(base: str, worker: str) -> str:
    """Адрес базы процесса: тот же сервер, имя базы с суффиксом процесса."""
    url = make_url(base)
    return url.set(database=f"{url.database}_{worker}").render_as_string(hide_password=False)


async def _ensure_database(base: str, name: str) -> None:
    import asyncpg

    dsn = make_url(base).set(drivername="postgresql").render_as_string(hide_password=False)
    conn = await asyncpg.connect(dsn)
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


def use_worker_database(env: MutableMapping[str, str]) -> None:
    worker, base = env.get("PYTEST_XDIST_WORKER"), env.get("TEST_DATABASE_URL")
    if not worker or not base:
        return
    url = worker_database_url(base, worker)
    asyncio.run(_ensure_database(base, make_url(url).database))
    env["TEST_DATABASE_URL"] = url
