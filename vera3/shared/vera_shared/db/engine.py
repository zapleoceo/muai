"""Async SQLAlchemy engine + session factory."""
from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import PurePath
from time import monotonic

from sqlalchemy import event, text
from sqlalchemy.exc import InvalidatePoolError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from vera_shared import flags


class Base(DeclarativeBase):
    """Base for all ORM models."""


_engine: AsyncEngine | None = None
AsyncSessionLocal: async_sessionmaker[AsyncSession] | None = None
PING_IDLE_S = 5.0  # соединение, вернувшееся в пул недавно и не закрытое, не проверяют

_LIMITS_SQL = text(
    "SELECT set_config('statement_timeout',"
    " COALESCE(CAST(:statement AS text), current_setting('statement_timeout')), true),"
    " set_config('lock_timeout',"
    " COALESCE(CAST(:lock AS text), current_setting('lock_timeout')), true),"
    " set_config('idle_in_transaction_session_timeout',"
    " COALESCE(CAST(:idle AS text), current_setting('idle_in_transaction_session_timeout')),"
    " true)")


def database_url() -> str:
    """Postgres URL из env. Дефолт для local-dev."""
    return os.environ.get(
        "DATABASE_URL",
        "postgresql+asyncpg://vera:vera@localhost:5432/vera",
    )


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("Engine not initialized. Call init_engine() first.")
    return _engine


def _pool_kwargs() -> dict:
    """Postgres connection-pool sizing from env — split out of init_engine so
    it's unit-testable without a real Postgres connection (the branch that
    calls this is SQLite-excluded, and CI's test suite runs on aiosqlite).

    pool_size = сколько соединений держим ОТКРЫТЫМИ постоянно (в простое).
    max_overflow = временные сверх пула, закрываются после использования.
    Раньше pool_size=10 на КАЖДУЮ из ~13 служб → ~57 idle-коннектов забивали
    память хоста (swap). 3 хватает низконагруженным сервисам; overflow=7
    сохраняет burst до 10 при пиках (эти соединения не висят в простое).
    DB_POOL_SIZE позволяет поднять на службе, которой реально нужно больше.
    """
    return {
        "pool_size": int(os.environ.get("DB_POOL_SIZE", "3")),
        "max_overflow": int(os.environ.get("DB_MAX_OVERFLOW", "7")),
        "pool_recycle": 1800,   # переоткрывать соединение раз в 30 мин (свежесть)
        "pool_timeout": 30,
    }


def _ping_idle(engine: AsyncEngine) -> None:
    """Проверка соединения перед выдачей, если оно простаивало `PING_IDLE_S` или уже закрыто.

    `pool_pre_ping` проверяет каждую выдачу, а это ещё BEGIN, запрос и ROLLBACK: половина обменов
    с базой у короткого чтения. Порвавшееся соединение обрабатывается так же: весь пул открывается заново."""
    @event.listens_for(engine.sync_engine, "checkin")
    def returned(connection, record) -> None:
        record.info["idle_since"] = monotonic()

    @event.listens_for(engine.sync_engine, "checkout")
    def taken(connection, record, proxy) -> None:
        since = record.info.pop("idle_since", None)  # нет у только что открытого
        if since is None or (monotonic() - since < PING_IDLE_S and not proxy.driver_connection.is_closed()):
            return
        dialect = engine.sync_engine.dialect
        try:
            dialect.do_ping(connection)
        except dialect.loaded_dbapi.Error as exc:
            if not dialect.is_disconnect(exc, connection, None):
                raise
            raise InvalidatePoolError() from exc


def _ms(seconds: float) -> str:
    return f"{max(0, round(seconds * 1000))}ms"


def _process_name() -> str:
    """`vera3 dashboard.app:app` — видно в pg_stat_activity, чья это сессия.

    Аргументы скриптов не берутся: в них бывают имена людей."""
    argv = sys.argv or [""]
    path = PurePath(argv[0])
    if path.stem == "uvicorn" and len(argv) > 1:
        return f"vera3 {argv[1]}"
    return f"vera3 {path.parent.name if path.stem == '__main__' else path.stem or 'python'}"


def _server_settings() -> dict[str, str]:
    """Сроки каждого соединения Postgres (asyncpg server_settings) — из env.

    Без них один зависший запрос или забытая открытая транзакция держат соединение
    пула и замки бесконечно. Кому законно нужно дольше — `allow_longer` в той же
    транзакции. 0 в env снимает срок. Только для asyncpg: SQLite тестов не трогаем.
    """
    name = os.environ.get("DB_APPLICATION_NAME") or _process_name()
    return {
        "application_name": name[:63],
        "statement_timeout": _ms(flags.number("DB_STATEMENT_TIMEOUT_S")),
        "lock_timeout": _ms(flags.number("DB_LOCK_TIMEOUT_S")),
        "idle_in_transaction_session_timeout": _ms(flags.number("DB_IDLE_IN_TRANSACTION_TIMEOUT_S")),
    }


def _connect_args(url: str) -> dict[str, dict[str, str]]:
    if not url.startswith("postgresql+asyncpg"):
        return {}
    return {"server_settings": _server_settings()}


def _statement_with_wait(lock_s: float) -> float:
    """Срок запроса, который сначала ждёт замок до `lock_s`. 0 — без срока."""
    usual = flags.number("DB_STATEMENT_TIMEOUT_S")
    return lock_s + usual if lock_s and usual else 0


async def allow_longer(db: AsyncSession | AsyncConnection, *,
                       statement_s: float | None = None,
                       lock_s: float | None = None,
                       idle_s: float | None = None) -> None:
    """Единственный способ дать транзакции сроки дольше умолчаний: SET LOCAL
    (`set_config(..., true)`) statement_timeout, lock_timeout и/или
    idle_in_transaction_session_timeout до конца текущей транзакции.
    None — оставить как есть, 0 — без срока. lock_timeout действует и на
    ожидание pg_advisory_xact_lock. Ожидание замка входит в statement_timeout, поэтому
    `lock_s` без `statement_s` продлевает и его: иначе запрос оборвался бы раньше. На SQLite (и подставках тестов) ничего не делает.
    """
    bind = db.bind if isinstance(db, AsyncSession) else db
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect != "postgresql" or (statement_s is None and lock_s is None and idle_s is None):
        return
    if lock_s is not None and statement_s is None:
        statement_s = _statement_with_wait(lock_s)
    await db.execute(_LIMITS_SQL, {
        "statement": None if statement_s is None else _ms(statement_s),
        "lock": None if lock_s is None else _ms(lock_s),
        "idle": None if idle_s is None else _ms(idle_s),
    })


async def init_engine(url: str | None = None, echo: bool = False) -> AsyncEngine:
    """Lazy инициализация engine. Idempotent."""
    global _engine, AsyncSessionLocal
    if _engine is not None:
        return _engine
    actual_url = url or database_url()
    kwargs: dict = {"echo": echo}
    # Pool sizing applies only to real databases, не SQLite.
    if not actual_url.startswith("sqlite"):
        kwargs.update(_pool_kwargs())
    if connect_args := _connect_args(actual_url):
        kwargs["connect_args"] = connect_args
    _engine = create_async_engine(actual_url, **kwargs)
    if not actual_url.startswith("sqlite"):
        _ping_idle(_engine)
    AsyncSessionLocal = async_sessionmaker(
        bind=_engine, expire_on_commit=False, class_=AsyncSession,
    )
    return _engine


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """Async session context manager. Auto-commit on success, rollback on error."""
    if AsyncSessionLocal is None:
        await init_engine()
    assert AsyncSessionLocal is not None
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def close_engine() -> None:
    """Shutdown — закрыть pool."""
    global _engine, AsyncSessionLocal
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        AsyncSessionLocal = None
