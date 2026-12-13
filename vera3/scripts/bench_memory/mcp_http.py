"""Async-клиент MCP Веры по Streamable HTTP — так же, как к памяти ходит внешний агент."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any

import httpx
from vera_shared.backoff import exp_backoff

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
# Cloudflare перед Верой отвечает 403 (error 1010) на дефолтные User-Agent HTTP-библиотек.
USER_AGENT = "vera-bench-memory/1"
RETRY_STATUS = frozenset({429, 502, 503, 504})
ATTEMPTS = 5


class McpError(RuntimeError):
    """JSON-RPC error или сбой транспорта после всех попыток."""


def parse_body(text: str) -> dict[str, Any]:
    body = text.strip()
    if body.startswith("{"):
        return json.loads(body)
    found: dict[str, Any] | None = None
    for line in body.splitlines():
        if line.startswith("data:") and line[5:].strip():
            found = json.loads(line[5:].strip())
    if found is None:
        raise McpError("MCP response has no JSON payload")
    return found


def result_text(result: dict[str, Any]) -> str:
    if isinstance(result.get("structuredContent"), dict):
        return json.dumps(result["structuredContent"], ensure_ascii=False)
    return "\n".join(c.get("text", "") for c in result.get("content") or [])


class McpSession:
    def __init__(self, url: str, token: str, client: httpx.AsyncClient) -> None:
        self._url = url
        self._token = token
        self._client = client
        self._session: str | None = None
        self._ids = 0
        self._init_lock = asyncio.Lock()

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION, "User-Agent": USER_AGENT}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        return headers

    async def _post(self, payload: dict[str, Any]) -> httpx.Response:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                resp = await self._client.post(self._url, json=payload, headers=self._headers())
            except httpx.TransportError as e:
                reason = f"transport: {e!r}"
            else:
                if resp.status_code not in RETRY_STATUS:
                    resp.raise_for_status()
                    return resp
                reason = f"HTTP {resp.status_code}"
            delay = exp_backoff(attempt, 2.0, cap=60.0, jitter=random.uniform(0.5, 1.0))
            log.warning("MCP %s, retry %d/%d in %.1fs", reason, attempt, ATTEMPTS, delay)
            await asyncio.sleep(delay)
        raise McpError(f"MCP unavailable after {ATTEMPTS} attempts")

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._ids += 1
        resp = await self._post({"jsonrpc": "2.0", "id": self._ids, "method": method,
                                 "params": params})
        reply = parse_body(resp.text)
        if "error" in reply:
            raise McpError(str(reply["error"].get("message", reply["error"])))
        return reply["result"]

    async def ensure_open(self) -> None:
        async with self._init_lock:
            if self._session is not None:
                return
            self._ids += 1
            resp = await self._post({"jsonrpc": "2.0", "id": self._ids, "method": "initialize",
                                     "params": {"protocolVersion": PROTOCOL_VERSION,
                                                "capabilities": {},
                                                "clientInfo": {"name": "bench-memory",
                                                               "version": "1"}}})
            self._session = resp.headers.get("Mcp-Session-Id") or ""
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def list_tools(self) -> list[dict[str, Any]]:
        await self.ensure_open()
        return list((await self._rpc("tools/list", {})).get("tools") or [])

    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Текст результата и признак isError (ошибка инструмента — тоже ответ агенту)."""
        await self.ensure_open()
        result = await self._rpc("tools/call", {"name": name, "arguments": arguments})
        return result_text(result), bool(result.get("isError"))
