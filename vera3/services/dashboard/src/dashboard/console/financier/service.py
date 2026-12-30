"""Проходы Финансиста: дневной разбор каждые пять минут, очередь старых и ночной пересчёт раз в сутки.

Их вызывает роль движка (`engine_role.intake`). FINANCIER=off — ничего не читает, не пишет и не зовёт модель.
Ночь — тихий час по Asia/Ho_Chi_Minh (FINANCIER_NIGHT_HOUR, по умолчанию 3).
"""
from __future__ import annotations

from datetime import UTC, date, datetime

from vera_shared import flags
from vera_shared.timeutil import OWNER_TZ, utc_naive_now
from zoneinfo import ZoneInfo

from dashboard.console.finance import scope
from dashboard.console.financier import backlog, flag, gate, passes, runs, schema
from dashboard.console.financier.tools import Ctx

ZONE = ZoneInfo(OWNER_TZ)
DAILY_EVERY_S = 300


def night_hour() -> int:
    return int(flags.number("FINANCIER_NIGHT_HOUR")) % 24


async def _nightly_done(day: date) -> bool:
    last = await runs.recent("nightly", 1)
    if not last:
        return False
    return last[0]["finished_at"].replace(tzinfo=UTC).astimezone(ZONE).date() == day


async def _guarded(kind: str, run: passes.Pass, ctx: Ctx) -> None:
    started = utc_naive_now()
    try:
        await run(ctx, await gate.engine(ctx.refs))
    except Exception as exc:
        await runs.record(kind, started, utc_naive_now(), "error", {}, error_kind=type(exc).__name__)
        raise


async def context(now: datetime) -> Ctx:
    return Ctx(await scope.confirmed_refs(), now.astimezone(ZONE).date())


async def cycle(now: datetime) -> list[str]:
    """Дневной проход, очередь старых и ночной пересчёт; возвращает, какие прогоны сделаны."""
    if not flag.enabled():
        return []
    await schema.require()
    local, ctx = now.astimezone(ZONE), await context(now)
    await _guarded("daily", passes.daily_pass, ctx)
    done = ["daily"]
    await backlog.guarded(ctx)
    if local.hour == night_hour() and not await _nightly_done(local.date()):
        await _guarded("nightly", passes.nightly_pass, ctx)
        done.append("nightly")
    return done
