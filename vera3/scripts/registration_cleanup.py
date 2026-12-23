#!/usr/bin/env python
"""План архива неактивных регистраций Офиса и сверка проверочной пачки. Только чтение, handle, ключи и подписи не печатаются.

    docker exec -i vera3-dashboard python - [--rows] < scripts/registration_cleanup.py
"""
from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict

from sqlalchemy import text
from vera_shared.db.engine import get_session, init_engine
from vera_shared.room.registration_cleanup import cleanup_report


async def main(rows: bool) -> None:
    await init_engine()
    async with get_session() as s:
        await s.execute(text("SET TRANSACTION READ ONLY"))
        report, plan = await cleanup_report(s)
    out = {**report, **({"rows": [asdict(d) for d in plan]} if rows else {})}
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", action="store_true", help="решение по каждому экземпляру")
    asyncio.run(main(ap.parse_args().rows))
