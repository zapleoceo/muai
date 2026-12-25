"""Вызов приёмника через закрытый Unix-сокет: WhatsApp и личный Zalo.

Сбой пишется в журнал через `outbound`: приёмник, действие, тип ошибки, код ответа и
длительность, повторы свёрнуты. Путь сокета, тело запроса и ответа туда не попадают.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import HTTPException

from dashboard.console import outbound

log = logging.getLogger(__name__)
_EVENT = "receiver call failed"


async def ask(socket: str | None, action: str, body: dict, *, name: str, timeout: float = 2) -> dict:
    """Ответ приёмника словарём или 503 «Приёмник … недоступен» (уже записанный в журнал)."""
    down = f"Приёмник {name} недоступен"
    if not socket:
        outbound.note(_EVENT, error="NotConfigured", logger=log, receiver=name, action=action)
        raise outbound.noted(HTTPException(503, down))
    started = outbound.now()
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
        outbound.failed(_EVENT, exc, started=started, logger=log, receiver=name, action=action)
        raise outbound.noted(HTTPException(503, down)) from None
