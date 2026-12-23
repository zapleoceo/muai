"""Audit by default. Only --apply writes unambiguous userbot rows, batch by batch."""

from __future__ import annotations

import argparse
import asyncio
import json
import os

from vera_shared.db.engine import close_engine, init_engine
from vera_shared.db.telegram_rekey import normalize


async def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch", type=int, default=500)
    args = parser.parse_args()
    if not os.environ.get("DATABASE_URL"):
        parser.error("Set DATABASE_URL explicitly.")
    if args.batch <= 0:
        parser.error("--batch must be positive")
    await init_engine()
    try:
        counts = await normalize(write=args.apply, batch=args.batch)
        print(json.dumps(dict(counts), sort_keys=True))
        return (
            2
            if any(counts[key] for key in ("unknown", "inconsistent", "conflict"))
            else 0
        )
    finally:
        await close_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
