"""Своя база Postgres на каждый процесс pytest-xdist.

Интеграционные тесты пересоздают схему, поэтому два процесса на одной базе мешают
друг другу. Процесс `gw0` получает `<база>_gw0` и подменяет `TEST_DATABASE_URL`
до импорта тестовых модулей. Без xdist или без адреса базы ничего не меняет.
С адресом базы нужен явный `PYTEST_WORKER_DATABASES=1` и тестовый сервер, иначе
отказ ещё до подключения: случайный локальный запуск не создаст базу не там.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, MutableMapping

from sqlalchemy.engine import make_url

OPT_IN = "PYTEST_WORKER_DATABASES"
_TEST_HOSTS = ("localhost", "127.0.0.1")
_TEST_LOGIN = ("vera", "vera_test")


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


def _require_test_server(env: Mapping[str, str], base: str, worker: str) -> None:
    url = make_url(base)
    if (env.get(OPT_IN) != "1" or url.host not in _TEST_HOSTS or url.query
            or (url.username, url.database) != _TEST_LOGIN or not re.fullmatch(r"gw\d+", worker)):
        raise RuntimeError(
            f"pytest-xdist с Postgres: нужны {OPT_IN}=1, база vera_test пользователя vera "
            "на localhost и процесс gwN")


def use_worker_database(env: MutableMapping[str, str]) -> None:
    worker, base = env.get("PYTEST_XDIST_WORKER"), env.get("TEST_DATABASE_URL")
    if not worker or not base:
        return
    _require_test_server(env, base, worker)
    url = worker_database_url(base, worker)
    asyncio.run(_ensure_database(base, make_url(url).database))
    env["TEST_DATABASE_URL"] = url
