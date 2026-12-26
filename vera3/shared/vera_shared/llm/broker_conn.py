"""Соединение с AIbroker: адрес, ключ проекта, сроки HTTP и общий клиент процесса.

`_http` — один клиент на процесс; закрывает его `client.close_http_client`.
"""
from __future__ import annotations

import asyncio
import os

import httpx

BROKER_URL = os.environ.get("BROKER_URL", "").rstrip("/")
BROKER_PROJECT_KEY = os.environ.get("BROKER_PROJECT_KEY", "")
# Сроки HTTP раздельно. Один общий срок 120 с держал вызов к недоступному хосту
# две минуты. Соединение — 5 с; чтение (env BROKER_TIMEOUT_S) длиннее длинного
# опроса LONG_POLL_S (10 с); запись — отправка тела с фото.
BROKER_CONNECT_TIMEOUT_S = 5.0
BROKER_WRITE_TIMEOUT_S = 30.0
BROKER_TIMEOUT_S = float(os.environ.get("BROKER_TIMEOUT_S", "60"))
BROKER_POOL_TIMEOUT_S = 10.0
# /v1/embed отвечает в том же запросе, а Брокер перебирает до пяти ключей по 60 с:
# оборвать на 60-й секунде значит бросить оплаченный ответ второго ключа.
BROKER_EMBED_TIMEOUT_S = max(120.0, BROKER_TIMEOUT_S)


def broker_enabled() -> bool:
    return bool(BROKER_URL and BROKER_PROJECT_KEY)


# Shared httpx client — TLS handshake reuse for performance
_http: httpx.AsyncClient | None = None
_http_lock = asyncio.Lock()


async def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        async with _http_lock:
            # double-check: пока ждали лок, другая корутина могла уже создать
            if _http is None:
                _http = httpx.AsyncClient(
                    timeout=_timeouts(),
                    headers={"X-Project-Key": BROKER_PROJECT_KEY},
                )
    return _http


def _timeouts(read: float | None = None) -> httpx.Timeout:
    return httpx.Timeout(connect=BROKER_CONNECT_TIMEOUT_S, read=read or BROKER_TIMEOUT_S,
                         write=BROKER_WRITE_TIMEOUT_S, pool=BROKER_POOL_TIMEOUT_S)
