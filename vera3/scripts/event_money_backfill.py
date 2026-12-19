#!/usr/bin/env python
"""Дозаполнение денежных фактов `event_money` по личным событиям за 12 месяцев.

    python event_money_backfill.py --dry-run [--limit N]
    python event_money_backfill.py --apply [--months 12] [--after-id N] [--since-days 2]

Регламент — docs/deploy-ops.md. LLM и внешние сервисы не вызываются. Идёт под общим
advisory-локом дозаполнителей писем (не запустится вместе с gmail_thread_backfill).
Нужна миграция 098 и `VERA_FINANCE_SOURCES` в окружении.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
from datetime import timedelta

from vera_shared.backfill_lock import BackfillBusy, exclusive_backfill
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.money.backfill import run
from vera_shared.timeutil import utc_naive_now


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="только счётчики (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="записать суммы в event_money")
    p.add_argument("--months", type=int, default=12)
    p.add_argument("--since-days", type=int, help="вместо --months: только последние N суток")
    p.add_argument("--batch", type=int, default=500)
    p.add_argument("--pause", type=float, default=0.3, help="секунд между пачками")
    p.add_argument("--after-id", type=int, default=0, help="продолжить с id")
    p.add_argument("--limit", type=int, help="событий за прогон")
    return p


async def _main(a: argparse.Namespace) -> None:
    await init_engine()
    try:
        since = utc_naive_now() - timedelta(days=a.since_days) if a.since_days else None
        async with exclusive_backfill():
            report = await run(a.apply, a.months, a.batch, a.pause, a.after_id, a.limit, since)
        print(json.dumps(dataclasses.asdict(report), ensure_ascii=False, indent=2))
    except BackfillBusy as e:
        print(f"занято: {e}")
        raise SystemExit(2) from e
    finally:
        await close_engine()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_main(_parser().parse_args()))
