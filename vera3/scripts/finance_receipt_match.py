#!/usr/bin/env python
"""Привязка чеков из event_money к операциям Финансов (D3, шаг 1, без vision).

    python finance_receipt_match.py --dry-run [--months 12] [--window-days 3] [--limit N]
    D3_RECEIPTS=on python finance_receipt_match.py --apply
    D3_RECEIPTS=on python finance_receipt_match.py --rollback   # снять d3:auto и d3:review

Без `D3_RECEIPTS=on` запись запрещена. Регламент — docs/finance-receipts.md.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging

from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.finance import receipts


async def _main(a: argparse.Namespace) -> None:
    await init_engine()
    try:
        async with get_session() as s:
            if a.rollback:
                if not receipts.enabled():
                    raise SystemExit("D3_RECEIPTS не включён")
                print(json.dumps({"removed": await receipts.rollback(s)}))
                return
            report = await receipts.run(s, a.apply, a.months, a.window_days, limit=a.limit)
            print(json.dumps(dataclasses.asdict(report), ensure_ascii=False, indent=2))
    except PermissionError as e:
        raise SystemExit(str(e)) from e
    finally:
        await close_engine()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="только счётчики (по умолчанию)")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    p.add_argument("--months", type=int, default=12)
    p.add_argument("--window-days", type=int, default=receipts.WINDOW_DAYS)
    p.add_argument("--limit", type=int)
    asyncio.run(_main(p.parse_args()))
