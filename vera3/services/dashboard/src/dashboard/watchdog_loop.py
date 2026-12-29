"""Фоновый цикл сторожа задач: раз в минуту. Где он идёт, решает `background`.

Две последовательные группы из одного списка `steps()` идут по независимым таймерам.
Каждый шаг идёт под `asyncio.timeout(срок)` в `run_step`: сбой или истечение срока
пишется в журнал с именем шага и длительностью и не останавливает остальные шаги и
следующий проход. CancelledError (остановка дашборда) не глотается.

Сторож карточек (`office.janitor`) — раз в JANITOR_EVERY проходов: он спрашивает
публичный GitHub, а у того без токена 60 запросов в час.
Приём входящих (`office.mail_intake`, за `OFFICE_MAIL_INTAKE=on`) — каждый проход: писем мало.
Закрытие решённых инцидентов CI — с той же частотой, что сторож карточек: тот же лимит GitHub.
Срок хранения клипов голосовых просьб — раз в CLIP_RETENTION_EVERY (час): дашборд и так
держит этот цикл на проде, а клипы — его же страница."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from vera_shared.inbox.runtime_rapid.mark_read import after_ci
from vera_shared.office.janitor.service import run_once as janitor_once
from vera_shared.office.mail_intake.ci_close import run_once as ci_close_once
from vera_shared.office.mail_intake.ci_service import run_once as mail_intake_once
from vera_shared.room.session_forget import forget_step
from vera_shared.room.watchdog import run_once
from vera_shared.voice_clip_retention import purge_expired_clips

from dashboard.absent_responsible import replace_absent
from dashboard.console.inbox.mark_read_later import ask_later
from dashboard.console.revision_sync import sync as sync_revisions
from dashboard.dot_subscription import check_subscription
from dashboard.loops import pause
from dashboard.machine_watch import check_leads
from dashboard.personal_watch import check_personal
from dashboard.pm_presence import check_presence
from dashboard.pm_supervision import reconcile_office
from dashboard.watchdog_blocked import dispatch_blocked

log = logging.getLogger(__name__)
INTERVAL_S = 60
JANITOR_EVERY = 15  # проходов сторожа задач
CLIP_RETENTION_EVERY = 60
_EXTERNAL = {"janitor", "mail_intake", "ci_incidents", "github_revisions"}
_clock = time.monotonic


@dataclass(frozen=True)
class WatchdogStep:
    """Шаг надзора: `call` идёт не дольше `timeout_s`, раз в `every` проходов (с нулевого)."""
    name: str
    call: Callable[[], Awaitable[object]]
    timeout_s: float
    every: int = 1


async def _mail_intake() -> None:
    await mail_intake_once(on_bound=after_ci)
    await ask_later()


def steps(janitor_every: int = JANITOR_EVERY,
          clip_retention_every: int = CLIP_RETENTION_EVERY) -> list[WatchdogStep]:
    """Порядок — порядок прохода. Функции берутся по имени модуля в момент вызова
    (lambda), чтобы подмена в тестах и перезагрузка модуля работали как раньше."""
    return [
        WatchdogStep("pm_presence", lambda: check_presence(), 20),
        WatchdogStep("machine_leads", lambda: check_leads(), 20),
        WatchdogStep("personal_wait", lambda: check_personal(), 20),
        WatchdogStep("room_watchdog", lambda: run_once(), 60),
        WatchdogStep("absent_responsible", lambda: replace_absent(), 20),
        WatchdogStep("blocked_dispatch", lambda: dispatch_blocked(), 30),
        WatchdogStep("office_reconcile", lambda: reconcile_office(), 60),
        WatchdogStep("janitor", lambda: janitor_once(), 120, janitor_every),
        WatchdogStep("mail_intake", lambda: _mail_intake(), 90),
        WatchdogStep("ci_incidents", lambda: ci_close_once(), 90, janitor_every),
        WatchdogStep("forget_sessions", lambda: forget_step(), 30),
        WatchdogStep("clip_retention", lambda: purge_expired_clips(), 60, clip_retention_every),
        WatchdogStep("github_revisions", lambda: sync_revisions(), 38),
        WatchdogStep("dot_subscription", lambda: check_subscription(), 20, 10),
    ]


async def run_step(step: WatchdogStep) -> bool:
    """True — шаг прошёл. Сбой и истечение срока — в журнал с именем и длительностью."""
    started = time.monotonic()
    try:
        async with asyncio.timeout(step.timeout_s) as deadline:
            await step.call()
    except TimeoutError:
        if not deadline.expired():
            log.exception("watchdog step %s failed after %.1fs", step.name,
                          time.monotonic() - started)
            return False
        log.error("watchdog step %s timed out after %.1fs (limit %ss)", step.name,
                  time.monotonic() - started, step.timeout_s)
        return False
    except Exception:  # CancelledError — BaseException, уходит наверх
        log.exception("watchdog step %s failed after %.1fs", step.name,
                      time.monotonic() - started)
        return False
    return True


def _step(name: str) -> WatchdogStep:
    return next(s for s in steps() if s.name == name)


async def _run_group(plan: list[WatchdogStep], interval_s: float, start: float,
                     owner: asyncio.Task[object]) -> None:
    """Сроки привязаны к старту. Несколько пропущенных сроков дают один проход."""
    await pause(0)  # у Loops должна быть отметка обеих групп уже на первом шаге
    due = dict.fromkeys((step.name for step in plan), 0)
    tick = 0
    while True:
        for step in plan:
            if interval_s:
                tick = int((_clock() - start) // interval_s)
            if tick >= due[step.name]:
                due[step.name] = (tick // step.every + 1) * step.every
                try:
                    await run_step(step)
                except asyncio.CancelledError:
                    # TaskGroup сам не переносит отмену шага на соседнюю группу.
                    # Отмена отдыха через Loops.finish сюда не попадает.
                    if not owner.cancelling():
                        owner.cancel()
                    raise
                # Loops.finish позволяет закончить текущий шаг, но не начать следующий.
                await pause(0)
        tick = min(due.values())
        await pause(max(0.0, start + tick * interval_s - _clock()))


async def watchdog_loop(interval_s: float = INTERVAL_S,
                        janitor_every: int = JANITOR_EVERY,
                        clip_retention_every: int = CLIP_RETENTION_EVERY) -> None:
    plan = steps(janitor_every, clip_retention_every)
    start = _clock()
    owner = asyncio.current_task()
    assert owner is not None
    async with asyncio.TaskGroup() as group:
        for external, name in ((False, "watchdog-db"), (True, "watchdog-io")):
            lane = [step for step in plan if (step.name in _EXTERNAL) == external]
            if lane:
                group.create_task(_run_group(lane, interval_s, start, owner), name=name)


async def janitor_pass() -> None:
    """Сбой сторожа карточек не останавливает сторожа задач."""
    await run_step(_step("janitor"))


async def mail_intake_pass() -> None:
    """Сбой приёма входящих не останавливает сторожа: курсор стоит, письмо разберётся позже."""
    await run_step(_step("mail_intake"))


async def clip_retention_pass() -> None:
    await run_step(_step("clip_retention"))


async def forget_pass() -> None:
    """Давно молчащие исполнители удаляются, их карточки возвращаются в очередь (OFFICE_FORGET_SESSIONS)."""
    await run_step(_step("forget_sessions"))
