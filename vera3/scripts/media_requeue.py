#!/usr/bin/env python
"""Ручной запуск ухода за очередью медиа: та же функция, что media-worker зовёт сам раз в три часа.

    docker exec vera3-gateway python /app/scripts/media_requeue.py
    python scripts/media_requeue.py --dry-run   # показать, ничего не меняя
"""
from __future__ import annotations

import argparse
import asyncio
import logging

from vera_shared.db.engine import init_engine
from vera_shared.media_requeue import run


async def main(dry_run: bool) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    await init_engine()
    await run(dry_run=dry_run)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="показать, что сделал бы; ничего не менять")
    asyncio.run(main(ap.parse_args().dry_run))
