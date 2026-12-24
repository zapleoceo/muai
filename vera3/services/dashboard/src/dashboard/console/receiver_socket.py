"""Вызов приёмника через закрытый Unix-сокет: WhatsApp и личный Zalo."""
from __future__ import annotations

import asyncio

import httpx
from fastapi import HTTPException


async def ask(socket: str | None, action: str, body: dict, *, name: str, timeout: float = 2) -> dict:
    """Ответ приёмника словарём или 503 «Приёмник … недоступен»."""
    down = f"Приёмник {name} недоступен"
    if not socket:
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
    except (httpx.HTTPError, TimeoutError, OSError, ValueError):
        raise HTTPException(503, down) from None
