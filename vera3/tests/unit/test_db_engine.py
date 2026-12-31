"""vera_shared.db.engine — pool sizing, Postgres limits and `allow_longer`.

`_pool_kwargs()` and `_server_settings()` are split out of `init_engine()` specifically so
they're unit-testable without a real Postgres connection: `init_engine`'s pool-sizing and
connect_args branches are Postgres-only (skipped for SQLite), and this test suite runs on
aiosqlite — same pattern as AIbroker's diff-cover/SQLite gate fix. Сами сроки на живом
Postgres — tests/integration/test_db_limits_pg.py.
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import aiosqlite
import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from vera_shared.db import engine as engine_module
from vera_shared.db.engine import (
    _connect_args,
    _ping_idle,
    _pool_kwargs,
    _process_name,
    _server_settings,
    _statement_with_wait,
    allow_longer,
)

LIMIT_ENV = ("DB_STATEMENT_TIMEOUT_S", "DB_LOCK_TIMEOUT_S", "DB_IDLE_IN_TRANSACTION_TIMEOUT_S",
             "DB_APPLICATION_NAME")


def test_pool_kwargs_defaults():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("DB_POOL_SIZE", None)
        os.environ.pop("DB_MAX_OVERFLOW", None)
        kw = _pool_kwargs()
    assert kw["pool_size"] == 3
    assert kw["max_overflow"] == 7
    assert "pool_pre_ping" not in kw  # проверяет _ping_idle
    assert kw["pool_recycle"] == 1800
    assert kw["pool_timeout"] == 30


def test_pool_kwargs_reads_env_overrides():
    with patch.dict(os.environ, {"DB_POOL_SIZE": "10", "DB_MAX_OVERFLOW": "20"}):
        kw = _pool_kwargs()
    assert kw["pool_size"] == 10
    assert kw["max_overflow"] == 20


@pytest.mark.asyncio
async def test_only_an_idle_or_closed_connection_is_checked(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pool.db'}")
    _ping_idle(engine)
    dialect = engine.sync_engine.dialect
    pings, closed, broken = [], [], []

    def ping(connection):
        pings.append(connection)
        if broken:
            broken.clear()
            raise dialect.loaded_dbapi.OperationalError("gone")
        return True

    monkeypatch.setattr(dialect, "do_ping", ping)
    monkeypatch.setattr(dialect, "is_disconnect", lambda *_: True)
    monkeypatch.setattr(aiosqlite.Connection, "is_closed", lambda _: bool(closed), raising=False)

    async def use():
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT 1")) == 1

    for _ in range(3):
        await use()
    assert pings == []
    closed.append(True)
    await use()
    assert len(pings) == 1
    closed.clear()
    monkeypatch.setattr(engine_module, "PING_IDLE_S", 0)
    broken.append(True)
    await use()  # порвалось в простое: запрос идёт по новому соединению
    assert len(pings) == 2
    await engine.dispose()


def test_server_settings_defaults_30_10_60():
    with patch.dict(os.environ, {}, clear=False):
        for name in LIMIT_ENV:
            os.environ.pop(name, None)
        settings = _server_settings()
    assert settings["statement_timeout"] == "30000ms"
    assert settings["lock_timeout"] == "10000ms"
    assert settings["idle_in_transaction_session_timeout"] == "60000ms"
    assert settings["application_name"].startswith("vera3 ")
    assert len(settings["application_name"]) <= 63


def test_server_settings_read_env():
    env = {"DB_STATEMENT_TIMEOUT_S": "5", "DB_LOCK_TIMEOUT_S": "0.5",
           "DB_IDLE_IN_TRANSACTION_TIMEOUT_S": "0", "DB_APPLICATION_NAME": "dashboard"}
    with patch.dict(os.environ, env):
        settings = _server_settings()
    assert settings == {"application_name": "dashboard", "statement_timeout": "5000ms",
                        "lock_timeout": "500ms", "idle_in_transaction_session_timeout": "0ms"}


@pytest.mark.parametrize(("argv", "name"), [
    (["/usr/local/bin/uvicorn", "dashboard.app:app", "--port", "8000"], "vera3 dashboard.app:app"),
    (["/app/src/vera_hub/__main__.py"], "vera3 vera_hub"),
    (["scripts/manage_nicknames.py", "add", "Имя"], "vera3 manage_nicknames"),
    ([""], "vera3 python"),
])
def test_process_name_has_no_script_arguments(argv, name):
    with patch("sys.argv", argv):
        assert _process_name() == name


def test_connect_args_only_for_asyncpg():
    assert _connect_args("sqlite+aiosqlite:///:memory:") == {}
    assert set(_connect_args("postgresql+asyncpg://u:p@h/db")["server_settings"]) == {
        "application_name", "statement_timeout", "lock_timeout",
        "idle_in_transaction_session_timeout"}


@pytest.mark.asyncio
async def test_allow_longer_is_a_no_op_on_sqlite():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await allow_longer(conn, statement_s=120, lock_s=60, idle_s=0)
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await engine.dispose()


class _Dialect:
    name = "postgresql"


class _PgConn:
    dialect = _Dialect()

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))


@pytest.mark.asyncio
async def test_allow_longer_sets_local_only_what_is_asked():
    conn = _PgConn()
    await allow_longer(conn, lock_s=60)
    await allow_longer(conn)  # нечего менять — запроса нет
    (sql, params), = conn.calls
    assert sql.count(", true)") == 3  # все три — set_config(..., is_local=true), т.е. SET LOCAL
    assert params == {"statement": "90000ms", "lock": "60000ms", "idle": None}


@pytest.mark.parametrize(("usual", "lock_s", "expected"), [
    ("30", 60, 90), ("0", 60, 0), ("30", 0, 0)])
def test_lock_wait_fits_into_the_statement_limit(monkeypatch, usual, lock_s, expected):
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_S", usual)
    assert _statement_with_wait(lock_s) == expected


def test_every_database_service_can_change_the_limits():
    compose = Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml"
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    with_db = {name: s["environment"] for name, s in services.items()
               if "DATABASE_URL" in (s.get("environment") or {})}
    assert with_db
    for name, env in with_db.items():
        assert {"DB_STATEMENT_TIMEOUT_S", "DB_LOCK_TIMEOUT_S",
                "DB_IDLE_IN_TRANSACTION_TIMEOUT_S"} <= set(env), name
