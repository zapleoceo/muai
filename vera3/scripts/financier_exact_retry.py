"""Адресная повторная сверка одного проведённого чека из приватного контура DOT."""
from __future__ import annotations

import asyncio
import sys
from getpass import getpass

from vera_shared.db.engine import close_engine, init_engine


async def main() -> None:
    if not sys.stdin.isatty():
        raise SystemExit("Откройте приватный интерактивный терминал DOT.")
    from dashboard.console.financier import pair_pending

    ref = getpass("Внутренняя ссылка на проведённый чек: ").strip()
    await init_engine()
    try:
        if not await pair_pending.remember_historical(ref):
            raise SystemExit("Точный кандидат не подтверждён.")
        print("Кандидат сохранён для штатного прохода Финансиста.")
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
