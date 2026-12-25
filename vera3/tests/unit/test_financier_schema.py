"""FIN-09: таблицы сверяются один раз при старте; нехватка — понятная ошибка, а не тихий пропуск."""
from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from dashboard.console.financier import flag, passes, schema, service
from financier_support import sql

pytestmark = pytest.mark.asyncio


async def test_missing_tables_are_named_and_the_loop_survives(sqlite_db, monkeypatch, caplog):
    monkeypatch.setattr(schema, "_checked", False)
    monkeypatch.setattr(flag, "enabled", lambda: True)
    started = []

    async def daily(*_):
        started.append(1)
    monkeypatch.setattr(passes, "daily_pass", daily)
    with caplog.at_level(logging.ERROR), pytest.raises(schema.SchemaMissing, match="fin_transactions"):
        await service.cycle(datetime.now(UTC))
    assert "примените миграции" in caplog.text and not started

    async def tick(now):
        await service.cycle(now)
    monkeypatch.setattr(service, "tick", tick)

    class Stop(BaseException):
        pass

    async def sleep(_):
        raise Stop
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    with pytest.raises(Stop):  # цикл дошёл до ожидания: ошибка схемы процесс не роняет
        await service.loop()


async def test_the_catalogue_is_asked_once(sqlite_db, monkeypatch):
    monkeypatch.setattr(schema, "_checked", False)
    monkeypatch.setattr(schema, "TABLES", ("one_table",))
    await sql(sqlite_db, "CREATE TABLE one_table (id INTEGER)")
    await schema.require()
    await sql(sqlite_db, "DROP TABLE one_table")
    await schema.require()
