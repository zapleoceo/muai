"""vera3-dashboard-reader: тяжёлые чтения стола отдельно от остального Пульта (docs/pult-reader.md).

Отдаёт только адреса из `READS` и только GET: код экранов, вход и заголовки защиты те же, что у Пульта.
Поручения, входы, живой поток и циклы держат состояние в памяти процесса, поэтому остаются в Пульте.
"""
from __future__ import annotations

import gc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.routing import Route
from vera_shared.db.engine import close_engine, init_engine

from dashboard.app import app as pult
from dashboard.console import broker_api
from dashboard.console.studio_team import finance_read_stats

#: Тот же список в infra/nginx/my.zapleo.com.conf.
READS = tuple("/console/api/" + path for path in (
    "activity", "agents", "agents/activity", "desktop/attention", "desktop/gantt", "desktop/questions",
    "finance/financier", "inbox", "inbox/feed", "names", "overview", "queue/board", "queue/changes", "sla"))


@asynccontextmanager
async def lifespan(_: Starlette) -> AsyncIterator[None]:
    await init_engine()
    gc.collect()
    gc.freeze()  # как у Пульта: код и модели живут до остановки
    try:
        yield
    finally:
        await finance_read_stats.stop()
        await broker_api.close()
        await close_engine()


app = Starlette(routes=[Route(path, pult, methods=["GET"]) for path in (*READS, "/healthz")], lifespan=lifespan)
