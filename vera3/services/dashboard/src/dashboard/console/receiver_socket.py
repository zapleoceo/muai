"""Вызов приёмника через закрытый Unix-сокет: WhatsApp и личный Zalo.

Сбой пишется в журнал: приёмник, действие, тип ошибки и код ответа. Путь сокета, тело
запроса и ответа туда не попадают.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import HTTPException

log = logging.getLogger(__name__)


async def ask(socket: str | None, action: str, body: dict, *, name: str, timeout: float = 2) -> dict:
    """Ответ приёмника словарём или 503 «Приёмник … недоступен»."""
    down = f"Приёмник {name} недоступен"
    if not socket:
        log.warning("receiver call failed receiver=%s action=%s error=NotConfigured status=-", name, action)
        raise HTTPException(503, down)
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket), timeout=timeout, trust_env=False,
        ) as client:
            response = await client.post(f"http://receiver/{action}", json=body)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
    except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else "-"
        log.warning("receiver call failed receiver=%s action=%s error=%s status=%s",
                    name, action, type(exc).__name__, status)
        raise HTTPException(503, down) from None
