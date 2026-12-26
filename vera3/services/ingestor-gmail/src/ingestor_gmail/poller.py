"""Gmail poller — раз в N сек тянет новые письма из каждого активного аккаунта.

Использует OAuth refresh_token (сохранены в gmail_accounts). Не требует
re-auth — Google продлевает access_token из refresh.

Здесь точка входа службы: расписание по ящикам (`schedule`), внутренний
`/hub/{op}` и цикл. Опрос ящика — `mailbox_poll`, прогон — `mailbox_sync`,
состояние ящика — `mailbox`, окно и дедуп — `gmail_cursor`; транспорт —
`gmail_api`, разбор письма — `message_parse`, SQL — `gmail_store`. Имена
берите из их модулей: отсюда они не реэкспортируются. Раскладка —
`docs/gmail-poller.md`.
"""
from __future__ import annotations

import asyncio
import logging
from time import monotonic

from vera_shared.db.engine import init_engine

from ingestor_gmail.gmail_store import load_pollable_accounts
from ingestor_gmail.mailbox import Mailbox
from ingestor_gmail.mailbox_poll import POLL_S, poll_account

log = logging.getLogger("gmail")


async def schedule(boxes: dict[int, Mailbox]) -> None:
    """One job per mailbox. A slow mailbox never delays another one."""
    accounts = {acc.id: acc for acc in await load_pollable_accounts()}
    for key, box in list(boxes.items()):
        if box.task:
            if not box.task.done():
                continue
            if not box.task.cancelled() and box.task.exception():
                log.error("Cannot record Gmail status for account %s", key)
            box.task = None
        if key not in accounts:
            del boxes[key]
    for key, account in accounts.items():
        box = boxes.setdefault(key, Mailbox())
        if box.task is None:
            box.task = asyncio.create_task(poll_account(account, box))


async def start_hub_server():
    """Internal `/hub/{op}` for the MCP hub, on :8000 inside the Docker network only."""
    import uvicorn
    from fastapi import FastAPI

    from ingestor_gmail.hub_http import router
    from ingestor_gmail.mark_read import router as mark_read_router

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.include_router(router())
    app.include_router(mark_read_router())
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8000,
                                           log_level="warning", access_log=False))
    return asyncio.create_task(server.serve())


async def main_loop() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    await init_engine()
    boxes: dict[int, Mailbox] = {}
    _hub_task = await start_hub_server()
    log.info("Gmail history polling every %ss", POLL_S)
    while True:
        start = monotonic()
        try:
            await schedule(boxes)
        except Exception as error:
            log.error("Gmail scheduler: %s", type(error).__name__)
        await asyncio.sleep(max(1, POLL_S - (monotonic() - start)))


if __name__ == "__main__":
    asyncio.run(main_loop())
