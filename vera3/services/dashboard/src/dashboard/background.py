"""Какие фоновые циклы есть у Пульта и где они идут: в процессе экранов или в службе vera3-pult-worker."""
from __future__ import annotations

import asyncio
from functools import partial

from vera_shared import flags

from dashboard import dependency_ready, threads_worker, watchdog_loop
from dashboard.console import (
    office_telemetry,
    pm_server_role,
    prompt_nightly,
)
from dashboard.console.department import roles
from dashboard.console.finance import (
    bybit_worker,
    fx_worker,
    letter_post,
    mono_sync,
    poster_sync,
)
from dashboard.console.finance import service as finance_service
from dashboard.console.financier import engine_role as financier_role
from dashboard.console.financier import flag as financier_flag
from dashboard.console.financier import service as financier
from dashboard.console.inbox import finance_worker as finance_inbox
from dashboard.console.inbox import worker as inbox_worker
from dashboard.console.studio_team import scheduler
from dashboard.loops import Spec

LONG_S = 7200  # ночные проходы ждут модель подолгу

for role in (financier_role.ROLE, pm_server_role.ROLE):
    roles.register(role)


def runs_in_console() -> bool:
    """PULT_LOOPS=inproc (умолчание) — циклы рядом с экранами, service — в отдельной службе."""
    return flags.mode("PULT_LOOPS") != "service"


def specs(bybit_wake: asyncio.Event) -> list[Spec]:
    found = [
        Spec("threads-refresh", threads_worker.loop),
        Spec("room-watchdog", watchdog_loop.watchdog_loop),
        Spec("office-dependency-ready", dependency_ready.loop),
        Spec("office-dependency-replay", dependency_ready.replay_loop),
        Spec("prompt-nightly", prompt_nightly.loop, LONG_S),
        Spec("office-telemetry", office_telemetry.office_telemetry_loop),
        Spec("inbox-worker", inbox_worker.loop),
        Spec("finance-inbox", finance_inbox.loop),
        Spec("studio-worker", scheduler.loop),  # расписания Студии — только с CONSOLE_STUDIO_SCHEDULER=1
    ]
    if finance_service.runs_in_console():  # FINANCE_SYNC=service — эти циклы в vera3-finance
        found.append(Spec("finance-bybit", partial(bybit_worker.loop, bybit_wake)))
        if bybit_worker.ledger_enabled():
            found.append(Spec("finance-bybit-ledger", bybit_worker.ledger_loop))
        found += [Spec("finance-mono", mono_sync.loop), Spec("finance-fx", fx_worker.loop),
                  Spec("finance-poster", poster_sync.loop), Spec("finance-letters", letter_post.loop)]
        if financier_flag.enabled():
            found.append(Spec("financier", financier.loop, LONG_S))
    return found
