"""Клиент MCP Streamable HTTP к одному апстриму.

Сессия (`Mcp-Session-Id`) поднимается лениво и переживает вызовы; 404 на
сессию — один повтор с новым initialize. Ответ апстрима может быть JSON или
SSE-потоком: из потока берётся сообщение с нашим id. Тело ответа ограничено
MAX_BODY, чтобы один болтливый апстрим не съел память хаба.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from vera_hub.errors import UpstreamError
from vera_hub.upstream_token import OAuthToken

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "vera-hub", "version": "1.0"}
RPC_ERROR = -32000
MAX_BODY = 8 * 1024 * 1024
_ids = itertools.count(1)
_SCOPE = re.compile(r"(?<![\w:/.-])[a-z][a-z0-9_-]{0,30}(?::[a-z][a-z0-9_-]{0,30}){1,3}(?![\w:/@-])")


def is_reply(msg: Any, rid: int) -> bool:
    """Ответ на наш запрос, а не встречный запрос сервера с тем же id (ping и т.п.)."""
    return (isinstance(msg, dict) and "method" not in msg and msg.get("id") == rid
            and ("result" in msg or "error" in msg))


def result_of(msg: dict[str, Any]) -> dict[str, Any]:
    """`result` ответа апстрима; его ошибка — UpstreamError с любым кодом, даже пустым или текстовым."""
    if "error" in msg:
        err = msg["error"] if isinstance(msg["error"], dict) else {}
        try:
            code = int(err.get("code", RPC_ERROR))
        except (TypeError, ValueError, OverflowError):
            code = RPC_ERROR
        raise UpstreamError("rpc", str(err.get("message") or "upstream error"), code)
    result = msg.get("result")
    if not isinstance(result, dict):
        raise UpstreamError("protocol", "upstream result is not an object")
    return result


def _message_from_sse(text: str, rid: int) -> dict[str, Any] | None:
    for event in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in event.split("\n") if line.startswith("data:"))
        if not data:
            continue
        try:
            msg = json.loads(data)
        except ValueError:
            continue
        if is_reply(msg, rid):
            return msg
    return None


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class _Reply:
    status: int
    headers: httpx.Headers
    body: bytes


def missing_scopes(reply: _Reply, sent: str) -> str | None:
    """Каких прав не хватает ключу; None — сервер о правах не говорил.

    Из чужого ответа берутся только имена прав: сам текст может нести что угодно, даже наш ключ.
    """
    text = f"{reply.headers.get('www-authenticate', '')} {reply.body[:4096].decode('utf-8', 'replace')}"
    if reply.status != 403 or "insufficient_scope" not in text:
        return None
    found = [name for name in dict.fromkeys(_SCOPE.findall(text)) if name not in sent]
    return ", ".join(found[:4])


class HttpUpstream:
    def __init__(self, client: httpx.AsyncClient, url: str, headers: dict[str, str],
                 internal: bool = False, token: OAuthToken | None = None) -> None:
        self._client, self._url, self._headers, self._token = client, url, headers, token
        # имя агента уходит только внутренним апстримам (vera3-mcp), не чужим сервисам
        self._internal = internal
        self._session: str | None = None
        self._version = PROTOCOL_VERSION
        self._ready = False
        self._init_lock = asyncio.Lock()

    def _request_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        own = (extra or {}) if self._internal else {}
        headers = {"Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json", **own, **self._headers}
        if self._ready:
            headers["MCP-Protocol-Version"] = self._version
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        return headers

    async def _post(self, payload: dict[str, Any],
                    extra: dict[str, str] | None = None) -> _Reply:
        if self._token is None:
            return await self._send(payload, self._request_headers(extra))
        token = await self._token.get()
        reply = await self._send(payload, self._request_headers(extra) | _bearer(token))
        if reply.status == 401:  # вызов не выполнен, повтор безопасен и для записи
            token = await self._token.replace(token)
            reply = await self._send(payload, self._request_headers(extra) | _bearer(token))
        return reply

    async def _send(self, payload: dict[str, Any], headers: dict[str, str]) -> _Reply:
        try:
            async with self._client.stream("POST", self._url, json=payload,
                                           headers=headers) as resp:
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        raise UpstreamError("protocol", "upstream response too large")
                return _Reply(resp.status_code, resp.headers, bytes(body))
        except httpx.PoolTimeout as exc:
            raise UpstreamError("busy", "hub connection pool is exhausted") from exc
        except httpx.TimeoutException as exc:
            raise UpstreamError("timeout", "upstream timed out") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError("down", f"upstream unreachable: {type(exc).__name__}") from exc

    async def _rpc(self, method: str, params: dict[str, Any],
                   extra: dict[str, str] | None = None) -> dict[str, Any]:
        rid = next(_ids)
        resp = await self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                                extra)
        if resp.status == 404 and self._session:
            raise _SessionExpired
        if 300 <= resp.status < 400:
            raise UpstreamError("down", f"upstream redirected (HTTP {resp.status}): set the final URL")
        sent = f"{self._url} {self._headers}"
        if (scopes := missing_scopes(resp, sent)) is not None:
            raise UpstreamError("down", f"upstream needs scopes ({resp.status}): {scopes}")
        if resp.status in (401, 403):
            raise UpstreamError("down", f"upstream refused credentials ({resp.status})")
        if resp.status >= 400:
            raise UpstreamError("down", f"upstream HTTP {resp.status}")
        if method == "initialize" and resp.headers.get("mcp-session-id"):
            self._session = resp.headers["mcp-session-id"]
        msg = self._parse(resp, rid)
        return result_of(msg)

    @staticmethod
    def _parse(resp: _Reply, rid: int) -> dict[str, Any]:
        ctype = resp.headers.get("content-type", "")
        try:
            msg = (_message_from_sse(resp.body.decode("utf-8", "replace"), rid)
                   if "text/event-stream" in ctype else json.loads(resp.body))
        except ValueError as exc:
            raise UpstreamError("protocol", "upstream sent invalid JSON") from exc
        if not isinstance(msg, dict):
            raise UpstreamError("protocol", "upstream sent no JSON-RPC response")
        return msg

    async def _ensure_ready(self) -> None:
        async with self._init_lock:
            if self._ready:
                return
            self._session = None
            result = await self._rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO})
            self._version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
            self._ready = True
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        for attempt in (1, 2):
            await self._ensure_ready()
            try:
                return await self._rpc(method, params, extra)
            except _SessionExpired:
                self._ready = False
                if attempt == 2:
                    raise UpstreamError("down", "upstream keeps dropping the session") from None
        raise AssertionError("unreachable")

    async def close(self) -> None:
        self._ready = False
        if self._token is not None:
            await self._token.close()


class _SessionExpired(Exception):
    pass
