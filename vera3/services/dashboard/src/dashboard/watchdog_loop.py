"""Фоновый цикл сторожа задач: раз в минуту, из lifespan дашборда.

Сторож карточек (`office.janitor`) идёт в этом же цикле, но раз в JANITOR_EVERY:
он спрашивает публичный GitHub, а у того без токена 60 запросов в час.
Приём входящих (`office.mail_intake`, за `OFFICE_MAIL_INTAKE=on`) — каждый проход: писем мало.
Срок хранения клипов голосовых просьб — тут же, раз в CLIP_RETENTION_EVERY
(час): дашборд и так держит этот цикл на проде, а клипы — его же страница.
Дисциплина O1 (`office.pick.discipline`, OFFICE_DISCIPLINE) — каждый проход, после сторожа."""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from vera_shared.office.dispatch.wiring import pick_router
from vera_shared.office.janitor.service import run_once as janitor_once
from vera_shared.office.mail_intake.ci_service import run_once as mail_intake_once
from vera_shared.office.pick.discipline import discipline_pass
from vera_shared.room.registration_cleanup import cleanup_step
from vera_shared.room.watchdog import run_once
from vera_shared.voice_clip_retention import purge_expired_clips

from dashboard.absent_responsible import replace_absent
from dashboard.console.inbox.mark_read import after_ci
from dashboard.console.inbox.mark_read_later import ask_later
from dashboard.pm_presence import check_presence
from dashboard.pm_supervision import reconcile_office
from dashboard.watchdog_blocked import dispatch_blocked

log = logging.getLogger(__name__)
INTERVAL_S = 60
JANITOR_EVERY = 15  # проходов сторожа задач
CLIP_RETENTION_EVERY = 60


async def watchdog_loop(interval_s: float = INTERVAL_S,
                        janitor_every: int = JANITOR_EVERY,
                        clip_retention_every: int = CLIP_RETENTION_EVERY) -> None:
    tick = 0
    while True:
        try:
            await check_presence()
        except Exception:
            log.exception("PM presence check failed")
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watchdog pass crashed")
        await discipline_step()
        try:
            await replace_absent()
        except Exception:
            log.exception("absent responsible pass failed")
        try:
            await dispatch_blocked()
        except Exception:
            log.exception("blocked task dispatch failed")
        try:
            await reconcile_office()
        except Exception:
            log.exception("Office PM reconciliation failed")
        if tick % janitor_every == 0:
            await janitor_pass()
        await mail_intake_pass()
        if tick % clip_retention_every == 0:
            await clip_retention_pass()
            await registration_cleanup_pass()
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


async def discipline_step() -> None:
    """Сбой дисциплины не останавливает сторожа: шаги допишет следующий проход."""
    try:
        await discipline_pass(pick_router())
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("office discipline pass crashed")


async def mail_intake_pass() -> None:
    """Сбой приёма входящих не останавливает сторожа: курсор стоит, письмо разберётся позже."""
    try:
        await mail_intake_once(on_bound=after_ci)
        await ask_later()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("office mail intake pass crashed")


async def clip_retention_pass() -> None:
    try:
        await purge_expired_clips()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("voice clip retention pass crashed")


async def registration_cleanup_pass() -> None:
    """Архив неактивных регистраций, одна пачка за проход. По умолчанию выключен."""
    try:
        if archived := await cleanup_step():
            log.info("registrations archived: %s", archived)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("registration cleanup pass crashed")


def start_watchdog() -> asyncio.Task[None]:
    return asyncio.create_task(watchdog_loop(), name="room-watchdog")


async def stop_watchdog(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
