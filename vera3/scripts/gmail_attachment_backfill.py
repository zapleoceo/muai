#!/usr/bin/env python
"""Дозаполнение текста вложений Gmail и денежных фактов (`event_money`) за 12 месяцев.

    python gmail_attachment_backfill.py --dry-run [--account A] [--limit N]
    python gmail_attachment_backfill.py --apply   [--account A] [--months 12] [--limit N]

Регламент — docs/deploy-ops.md. Личные ящики берутся из `VERA_FINANCE_SOURCES`. Под
общим advisory-локом с `gmail_thread_backfill.py`: два прогона одновременно не идут.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging

from ingestor_gmail.attachment_backfill import run
from vera_shared.backfill_lock import BackfillBusy, exclusive_backfill
from vera_shared.db.engine import close_engine, init_engine


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="только счётчики (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="дописать текст вложений и суммы")
    p.add_argument("--account")
    p.add_argument("--months", type=int, default=12)
    p.add_argument("--limit", type=int, help="писем на ящик")
    return p


async def _main(a: argparse.Namespace) -> None:
    await init_engine()
    try:
        async with exclusive_backfill():
            report = await run(a.apply, a.account, a.months, a.limit)
        print(json.dumps(dataclasses.asdict(report), ensure_ascii=False, indent=2))
    except BackfillBusy as e:
        print(f"занято: {e}")
        raise SystemExit(2) from e
    finally:
        await close_engine()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_main(_parser().parse_args()))
