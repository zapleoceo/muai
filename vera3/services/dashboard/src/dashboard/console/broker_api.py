"""One client from the owner console to the Broker's management API.

Every console route that talks to the Broker goes through `call` or `fetch`: one connection pool
(closed by `close` when the service stops), one table of refusals, one size limit and one timeout
that the caller may change. A write is never repeated: the Broker may already have done it.
A failure is logged with the call name, the error kind and the status only: no body, key or query.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
from fastapi import HTTPException

from dashboard.console import outbound

log =logging.getLogger(__name__)
ORIGIN = "https://aib.zapleo.com"
LIMIT = 2_000_000
TIMEOUT = 10.0
CONNECT_TIMEOUT = 3.0
NOT_CONNECTED = "Управление Брокером ещё не подключено на сервере пульта."
UNAVAILABLE = "Брокер сейчас недоступен. Попробуйте позже."
# The only Broker refusals that reach the browser; a caller may word them for its section.
# Anything else (401, 3xx, 5xx, other 4xx) becomes 503: a Broker 401 in the browser would read
# as the end of the owner's own session.
ERRORS: Mapping[int, str] = {
    403: "Управление ещё не подключено.",
    404: "Запись не найдена. Обновите список.",
    409: "Состояние изменилось. Обновите карточку.",
    422: "Проверьте значения полей.",
    429: "Брокер занят. Повторите через несколько секунд.",
}
_SUCCESS = (200, 201, 204)
_transport: httpx.AsyncBaseTransport | None = None  # tests put an in-memory transport here
_held: tuple[asyncio.AbstractEventLoop, str, httpx.AsyncClient] | None = None


@dataclass(frozen=True)
class Reply:
    """A Broker answer read in full, within the size limit."""

    status: int
    content: bytes
    content_type: str

    def json(self) -> Any:
        """Raises `ValueError` on a broken body."""
        return json.loads(self.content)


class Slow(HTTPException):
    """The Broker did not answer in time. A 503 unless the caller expects a slow answer."""


def note(name: str, kind: str, status: int | None = None, started: float | None = None) -> None:
    """Log a failed call: its name, the error kind, the status and the duration. Nothing else.

    Written through `outbound.note`: the same failure repeated is folded into one rare line."""
    outbound.note("broker call failed:", error=kind, status=status, started=started, logger=log, call=name)


def refusal(reply: Reply, words: Mapping[int, str] | None = None,
            unavailable: str = UNAVAILABLE) -> HTTPException:
    """The owner-facing error for a Broker status outside 200, 201 and 204."""
    if reply.status in ERRORS:
        return HTTPException(reply.status, (words or {}).get(reply.status, ERRORS[reply.status]))
    return HTTPException(503, unavailable)


def _key() -> str | None:
    key = os.getenv("BROKER_MANAGEMENT_KEY", "")
    if (not re.fullmatch("[a-f0-9]{64}", key) or key == os.getenv("BROKER_PROJECT_KEY")
            or os.getenv("BROKER_URL", "").rstrip("/") != ORIGIN):
        return None
    return key


async def _client(key: str) -> httpx.AsyncClient:
    """The shared pool. A new event loop (a test) or a new key gets a new pool.

    It accepts no cookies: one answer must not change the next request."""
    global _held
    loop = asyncio.get_running_loop()
    if _held is not None and _held[0] is loop and not _held[2].is_closed:
        if _held[1] == key:
            return _held[2]
        await _held[2].aclose()
    client = httpx.AsyncClient(base_url=ORIGIN, headers={"X-Console-Key": key}, transport=_transport,
                               cookies=CookieJar(DefaultCookiePolicy(allowed_domains=())),
                               timeout=httpx.Timeout(TIMEOUT, connect=CONNECT_TIMEOUT),
                               follow_redirects=False, trust_env=False)
    _held = (loop, key, client)
    return client


async def close() -> None:
    """Close the pool when the service stops."""
    global _held
    held, _held = _held, None
    if held is not None and not held[2].is_closed:
        await held[2].aclose()


async def fetch(name: str, method: str, path: str, *, body: Any = None,
                params: Mapping[str, Any] | None = None, timeout: float = TIMEOUT,
                limit: int = LIMIT, unavailable: str = UNAVAILABLE) -> Reply:
    """Send one request to `/management` + `path` and read the answer within `limit` bytes.

    No status check here: `call` does it, a caller with its own reading uses `refusal`."""
    key = _key()
    if key is None:
        note(name, "not_configured")
        raise HTTPException(503, NOT_CONNECTED)
    client = await _client(key)
    size = 0
    chunks: list[bytes] = []
    started = outbound.now()
    try:
        async with client.stream(method, "/management" + path, json=body, params=params,
                                 timeout=httpx.Timeout(timeout, connect=CONNECT_TIMEOUT)) as reply:
            status = reply.status_code
            content_type = reply.headers.get("content-type", "")
            async for chunk in reply.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    break
                chunks.append(chunk)
    except httpx.ReadTimeout:
        note(name, "ReadTimeout", started=started)
        raise Slow(503, unavailable) from None
    except httpx.HTTPError as error:
        note(name, type(error).__name__, started=started)
        raise HTTPException(503, unavailable) from None
    if size > limit:
        note(name, "too_large", status, started)
        raise HTTPException(503, unavailable)
    if status not in _SUCCESS:
        note(name, "refused", status, started)
    return Reply(status, b"".join(chunks), content_type)


async def call(name: str, method: str, path: str, body: Any = None, *,
               params: Mapping[str, Any] | None = None, words: Mapping[int, str] | None = None,
               unavailable: str = UNAVAILABLE, timeout: float = TIMEOUT, limit: int = LIMIT,
               shape: type | tuple[type, ...] = dict,
               refuse: Callable[[Reply], HTTPException] | None = None) -> Any:
    """A JSON call: 200 and 201 give the parsed body of type `shape`, 204 gives `{"ok": True}`.

    `words` rewords the refusals in `ERRORS`; `refuse` replaces the whole reading of a refusal."""
    reply = await fetch(name, method, path, body=body, params=params, timeout=timeout,
                        limit=limit, unavailable=unavailable)
    if reply.status == 204:
        return {"ok": True}
    if reply.status not in _SUCCESS:
        raise refuse(reply) if refuse else refusal(reply, words, unavailable)
    try:
        data = reply.json()
        if isinstance(data, shape):
            return data
    except ValueError:
        pass
    note(name, "bad_reply", reply.status)
    raise HTTPException(503, unavailable)
