"""Счётчики чтения Финансов при FINANCE_READ=shadow|pg_fallback: без сумм и текстов.

Журнал пульта для этого не годится: INFO в нём не виден, а при выкладке он пропадает вместе с контейнером.
Счёт копится в памяти, одна фоновая задача пишет итог целиком в документ своего процесса. Несохранённая запись
ничего не теряет: следующая удачная несёт весь итог, а повтор той же записи не удваивает счёт.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from contextvars import Context
from datetime import datetime
from typing import Any, Literal

from vera_shared.db.engine import get_session

from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st

log = logging.getLogger("dashboard.finance_read")
STORE = "finance_read_stats"
TIMEOUT_S = 2.0
RETRY_S = 30.0
PROCESS = f"{st.clock()}/{secrets.token_hex(3)}"  # один запуск пульта: после перезапуска документы новые
Outcome = Literal["same", "differ", "table", "stale", "error"]
OUTCOMES: tuple[Outcome, ...] = ("same", "differ", "table", "stale", "error")
PROBLEMS = ("differ", "stale", "error")
_totals: dict[str, dict[str, Any]] = {}
_unsaved: set[str] = set()
_writers: set[asyncio.Task[None]] = set()


def record(mode: str, outcome: Outcome, *, differ: int = 0, error: str | None = None) -> None:
    now, day = st.clock(), datetime.now(st.TZ).date().isoformat()
    key = f"{mode}:{day}:{PROCESS}"
    if key not in _totals:
        for old in _totals.keys() - _unsaved:
            del _totals[old]
        _totals[key] = {"mode": mode, "day": day, "process": PROCESS, "first_at": now, "reads": 0,
                        **dict.fromkeys(OUTCOMES, 0), "documents_differ": 0, "failed_writes": 0}
    total = _totals[key]
    total["at"] = now
    total["reads"] += 1
    total[outcome] += 1
    total["documents_differ"] += differ
    if outcome in PROBLEMS:
        total["last_problem"] = {"at": now, "outcome": outcome, "error": error or ""}
    _unsaved.add(key)
    if all(task.done() for task in _writers):
        # An empty context: the task must not see the Studio transaction of the caller.
        task = asyncio.get_running_loop().create_task(_write(), context=Context())
        _writers.add(task)
        task.add_done_callback(_writers.discard)


async def _write() -> None:
    while _unsaved:
        if not await _save():
            await asyncio.sleep(RETRY_S)


async def _save() -> bool:
    bodies = {key: dict(_totals[key]) for key in _unsaved}
    try:
        async with asyncio.timeout(TIMEOUT_S), get_session() as s:
            for key, body in bodies.items():
                await repo.upsert(s, STORE, key, body)
    except Exception as exc:  # noqa: BLE001 — счётчик вторичен, страница важнее
        for key in bodies:
            _totals[key]["failed_writes"] += 1
            _totals[key]["last_failed_write"] = {"at": st.clock(), "error": type(exc).__name__}
        log.warning("finance_read stats not saved: %s, reads waiting in %d documents", type(exc).__name__, len(bodies))
        return False
    _unsaved.difference_update(key for key, body in bodies.items() if _totals[key] == body)
    return True


async def drain() -> None:
    """Записать накопленное сейчас, без паузы между попытками. Не дольше TIMEOUT_S."""
    writers = list(_writers)
    for task in writers:
        task.cancel()  # прерванная запись безопасна: итог пишется целиком
    await asyncio.gather(*writers, return_exceptions=True)
    if _unsaved:
        await _save()


async def stop() -> None:
    """Остановка пульта: последняя запись с отметкой `stopped_at`. Нет отметки — итог процесса неполный."""
    for key, total in _totals.items():
        total["stopped_at"] = st.clock()
        _unsaved.add(key)
    await drain()
