#!/usr/bin/env python
"""Счётчики очереди знаний: по источникам, статусам и причинам отсева, остаток архива и отставание.

    docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts brain-triage \
        python /scripts/knowledge_queue_stats.py

Только чтение и только числа: ни текста, ни имён, ни аккаунтов. Нужны DATABASE_URL и миграция 129.
"""
from __future__ import annotations

import asyncio
import sys

from sqlalchemy.exc import ProgrammingError
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.knowledge.stats import format_stats, read_stats


async def main() -> int:
    await init_engine()
    try:
        print(format_stats(await read_stats()))
    except ProgrammingError:
        print("таблиц очереди знаний нет: накатите миграцию 129", file=sys.stderr)
        return 1
    finally:
        await close_engine()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
