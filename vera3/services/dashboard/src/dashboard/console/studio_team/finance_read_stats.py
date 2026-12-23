"""Счётчики чтения Финансов при FINANCE_READ=shadow|pg_fallback: документ на режим и день, без сумм и текстов.

Журнал пульта для этого не годится: INFO в нём не виден, а при выкладке он пропадает вместе с контейнером.
Запись идёт фоновой задачей в своей короткой транзакции: страница её не ждёт, чужая транзакция от неё не зависит.
"""
from __future__ import annotations

import asyncio
import logging
from contextvars import Context
from datetime import datetime
from typing import Any, Literal

from vera_shared.db.engine import get_session

from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st

log = logging.getLogger("dashboard.finance_read")
STORE = "finance_read_stats"
TIMEOUT_S = 2.0
MAX_PENDING = 20
Outcome = Literal["same", "differ", "table", "stale", "error"]
OUTCOMES: tuple[Outcome, ...] = ("same", "differ", "table", "stale", "error")
PROBLEMS = ("differ", "stale", "error")
_pending: set[asyncio.Task[None]] = set()


def record(mode: str, outcome: Outcome, *, differ: int = 0, error: str | None = None) -> None:
    if len(_pending) >= MAX_PENDING:
        log.warning("finance_read stats not saved: %d writes are waiting", len(_pending))
        return
    # An empty context: the task must not see the Studio transaction of the caller.
    task = asyncio.get_running_loop().create_task(_save(mode, outcome, differ, error), context=Context())
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _save(mode: str, outcome: Outcome, differ: int, error: str | None) -> None:
    day, now = datetime.now(st.TZ).date().isoformat(), st.clock()
    key = f"{mode}:{day}"
    changed: dict[str, Any] = {"at": now}
    if outcome in PROBLEMS:
        changed["last_problem"] = {"at": now, "outcome": outcome, "error": error or ""}
    added = {outcome: 1, "documents_differ": differ}
    first = {"id": key, "mode": mode, "day": day, "first_at": now, **dict.fromkeys(OUTCOMES, 0), **changed, **added}
    try:
        async with asyncio.timeout(TIMEOUT_S), get_session() as s:
            await repo.add_counts(s, STORE, key, first, changed, added)
    except Exception as exc:  # noqa: BLE001 — счётчик вторичен, страница важнее
        log.warning("finance_read stats not saved: %s", type(exc).__name__)


async def drain() -> None:
    """Дождаться начатых записей: при остановке пульта и в тестах. Каждая ограничена TIMEOUT_S."""
    await asyncio.gather(*_pending, return_exceptions=True)
