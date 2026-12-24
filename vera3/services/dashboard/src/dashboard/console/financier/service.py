"""Цикл Финансиста в dashboard или vera3-finance: дневной разбор каждые N минут, ночной пересчёт раз в сутки.

FINANCIER=off (по умолчанию) — цикл не запускается: ничего не читает, не пишет и не зовёт модель.
FINANCIER_ENGINE=on — тот же проход вызывает роль движка (`engine_role.intake`), а этот цикл простаивает.
Ночь — тихий час по Asia/Ho_Chi_Minh (FINANCIER_NIGHT_HOUR, по умолчанию 3).
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, date, datetime

from vera_shared.timeutil import OWNER_TZ, utc_naive_now
from zoneinfo import ZoneInfo

from dashboard.console.finance import scope
from dashboard.console.financier import agent, backlog, flag, passes, resume, runs
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.handoff import Handoff
from dashboard.console.financier.tools import Ctx

log = logging.getLogger(__name__)

ZONE = ZoneInfo(OWNER_TZ)
DAILY_EVERY_S = 300
DAILY_CAPABILITY = "chat:fast"
NIGHTLY_CAPABILITY = "chat:smart"


def night_hour() -> int:
    try:
        return int(os.environ.get("FINANCIER_NIGHT_HOUR", "3")) % 24
    except ValueError:
        return 3


async def _nightly_done(day: date) -> bool:
    last = await runs.recent("nightly", 1)
    if isinstance(last, Unavailable) or not last:
        return False
    return last[0]["finished_at"].replace(tzinfo=UTC).astimezone(ZONE).date() == day


async def _guarded(kind: str, run: passes.Pass, ctx: Ctx, ask: agent.Ask | Handoff) -> None:
    started = utc_naive_now()
    try:
        await run(ctx, ask)
    except Exception as exc:
        await runs.record(kind, started, utc_naive_now(), "error", {}, error_kind=type(exc).__name__)
        raise


async def context(now: datetime) -> Ctx:
    """Тексты операций видит только роль движка. Без неё `_ask` ведёт в общую очередь с бесплатной моделью."""
    return Ctx(await scope.confirmed_refs(), now.astimezone(ZONE).date(), texts=flag.engine_on())


def _ask(capability: str, workflow: str) -> agent.Ask | Handoff:
    if flag.engine_on():
        return Handoff(backlog=workflow == resume.BACKLOG)
    return agent.broker_ask(capability, workflow)


async def tick(now: datetime) -> list[str]:
    """Один шаг прежнего цикла. При включённом движке проходы вызывает только роль."""
    return [] if flag.engine_on() else await cycle(now)


async def cycle(now: datetime) -> list[str]:
    """Дневной проход, очередь старых и ночной пересчёт; возвращает, какие прогоны сделаны."""
    if not flag.enabled():
        return []
    local, ctx = now.astimezone(ZONE), await context(now)
    await _guarded("daily", passes.daily_pass, ctx, _ask(DAILY_CAPABILITY, "financier"))
    done = ["daily"]
    await backlog.guarded(ctx, _ask(DAILY_CAPABILITY, resume.BACKLOG))
    if local.hour == night_hour() and not await _nightly_done(local.date()):
        await _guarded("nightly", passes.nightly_pass, ctx, _ask(NIGHTLY_CAPABILITY, "financier-nightly"))
        done.append("nightly")
    return done


async def loop() -> None:
    while True:
        try:
            await tick(datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 — воркер не должен падать; тип ошибки виден в журнале
            log.warning("financier: %s", type(exc).__name__)
        await asyncio.sleep(DAILY_EVERY_S)
