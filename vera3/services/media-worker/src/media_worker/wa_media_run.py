"""CLI дозаполнения текста медиа WhatsApp (запуск в контейнере media-worker).

    python -m media_worker.wa_media_run --dry-run --limit 20
    python -m media_worker.wa_media_run --apply [--months 12] [--vision]
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging

from vera_shared.db.engine import close_engine, init_engine

from media_worker.whatsapp import run


async def _main(a: argparse.Namespace) -> None:  # pragma: no cover — склейка CLI
    await init_engine()
    try:
        report = await run(a.apply, a.months, a.limit, a.pause, a.vision)
        print(json.dumps(dataclasses.asdict(report), ensure_ascii=False, indent=2))
    finally:
        await close_engine()


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    p.add_argument("--months", type=int, default=12)
    p.add_argument("--limit", type=int)
    p.add_argument("--pause", type=float, default=1.0)
    p.add_argument("--vision", action="store_true",
                   help="отправлять картинки на vision (внешняя модель); без флага только документы")
    asyncio.run(_main(p.parse_args()))
