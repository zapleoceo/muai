#!/usr/bin/env python
"""Дозаполнение ключей цепочки писем Gmail (thread_id, message_id, in_reply_to).

    python gmail_thread_backfill.py --dry-run [--account A] [--limit N]
    python gmail_thread_backfill.py --apply   [--account A] [--limit N]

Регламент — docs/deploy-ops.md. LLM не вызывается, тело письма не скачивается.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging

from ingestor_gmail.thread_backfill import run
from vera_shared.db.engine import close_engine, init_engine


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="только счётчики (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="дописать ключи в metadata")
    p.add_argument("--account")
    p.add_argument("--limit", type=int, help="писем на ящик")
    return p


async def _main(args: argparse.Namespace) -> None:
    await init_engine()
    try:
        report = await run(args.apply, args.account, args.limit)
        print(json.dumps(dataclasses.asdict(report), ensure_ascii=False, indent=2))
    finally:
        await close_engine()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_main(_parser().parse_args()))
