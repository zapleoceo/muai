"""Telegram userbot — Telethon с StringSession из БД: точка запуска контейнера.

Слушает все incoming/outgoing сообщения из всех диалогов Димы.
Не зависит от файловой системы (нет sqlite3 baga в docker compose).
"""
from __future__ import annotations

import asyncio
import logging

from vera_shared.db.engine import init_engine

from ingestor_telegram.telegram_receivers import TelegramReceivers


async def main():
    import uvicorn

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()
    pool = TelegramReceivers()
    config = uvicorn.Config(pool.route, host="0.0.0.0", port=8000, interface="asgi3", lifespan="off",
                            log_level="warning", access_log=False)
    watcher = asyncio.create_task(pool.watch())
    try:
        await uvicorn.Server(config).serve()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
