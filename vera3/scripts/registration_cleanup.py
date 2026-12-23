#!/usr/bin/env python
"""План очистки регистраций исполнителей Офиса. По умолчанию только чтение (dry-run).

Печатает JSON: агрегация (сколько всего, сколько останется, по решениям, по учёткам, дубли одной
идентичности) и, с --rows, решение по каждому экземпляру. Handle, секреты и ключи не выводятся.

    docker exec vera3-gateway python /app/scripts/registration_cleanup.py            # план
    docker exec vera3-gateway python /app/scripts/registration_cleanup.py --rows     # план по строкам
    docker exec vera3-gateway python /app/scripts/registration_cleanup.py --apply --limit 20

--apply архивирует не больше --limit кандидатов, каждого в своей транзакции с перепроверкой
под блокировкой. Строки, карточки, события и аудит не удаляются (см. room.registration_cleanup).
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import timedelta

from vera_shared.db.engine import get_session, init_engine
from vera_shared.room.registration_cleanup import ARCHIVE_AFTER, BATCH, archive_expired, build_plan


async def main(apply: bool, rows: bool, days: float, limit: int) -> None:
    await init_engine()
    after = timedelta(days=days)
    async with get_session() as s:
        plan = await build_plan(s, archive_after=after)
    out = {"mode": "apply" if apply else "dry-run", "plan": plan.summary()}
    if rows:
        out["rows"] = plan.rows()
    if apply:
        out["result"] = await archive_expired(archive_after=after, limit=limit, by="cleanup-cli")
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="архивировать кандидатов (без флага — только план)")
    ap.add_argument("--rows", action="store_true", help="добавить решение по каждому экземпляру")
    ap.add_argument("--days", type=float, default=ARCHIVE_AFTER.total_seconds() / 86400,
                    help="сколько дней без пульса считать истёкшим (по умолчанию 7)")
    ap.add_argument("--limit", type=int, default=BATCH, help="не больше стольких архиваций за запуск")
    a = ap.parse_args()
    asyncio.run(main(a.apply, a.rows, a.days, a.limit))
