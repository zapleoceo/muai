"""Фоновый цикл сторожа задач: раз в минуту, из lifespan дашборда.

Сторож карточек (`office.janitor`) идёт в этом же цикле, но раз в JANITOR_EVERY:
он спрашивает публичный GitHub, а у того без токена 60 запросов в час.
Приём почты (`office.mail_intake`: CI за `OFFICE_MAIL_INTAKE=on`, обычные письма за
`OFFICE_MAIL_ROUTE=on`) — каждый проход: писем мало."""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from vera_shared.office.janitor.service import run_once as janitor_once
from vera_shared.office.mail_intake.ci_service import run_once as mail_intake_once
from vera_shared.office.mail_intake.mail_service import run_once as mail_route_once
from vera_shared.room.watchdog import run_once

log = logging.getLogger(__name__)
INTERVAL_S = 60
JANITOR_EVERY = 15  # проходов сторожа задач


async def watchdog_loop(interval_s: float = INTERVAL_S,
                        janitor_every: int = JANITOR_EVERY) -> None:
    tick = 0
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watchdog pass crashed")
        if tick % janitor_every == 0:
            await janitor_pass()
        await mail_intake_pass()
        tick += 1
        await asyncio.sleep(interval_s)


async def janitor_pass() -> None:
    """Сбой сторожа карточек не останавливает сторожа задач."""
    try:
        await janitor_once()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("janitor pass crashed")


async def mail_intake_pass() -> None:
    """Сбой приёма почты не останавливает сторожа: курсор стоит, письмо разберётся позже.
    Ветки CI и обычных писем независимы — падение одной не держит другую."""
    for name, step in (("ci", mail_intake_once), ("mail", mail_route_once)):
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("office mail intake %s pass crashed", name)


def start_watchdog() -> asyncio.Task[None]:
    return asyncio.create_task(watchdog_loop(), name="room-watchdog")


async def stop_watchdog(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
