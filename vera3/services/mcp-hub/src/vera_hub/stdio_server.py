"""Общий JSON-RPC по stdio для коннекторов хаба (`vera/github`, `aib/broker`).

Коннектор наследует `StdioTools` и задаёт `server_info`, `tool_specs` и `call_tool`; разбор
сообщений, коды ошибок JSON-RPC и чтение stdin здесь одни на всех. Права и списки инструментов
остаются в самих коннекторах.
"""
from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

PROTOCOL_VERSION = "2025-06-18"


class StdioTools:
    """MCP-сервер коннектора без транспорта: `handle(msg)` → ответ или None."""

    server_info: dict[str, str]  # имя и версия коннектора в ответе initialize

    def tool_specs(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def call_tool(self, name: str, args: dict[str, Any],
                        params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def handle(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or "id" not in msg:
            return None  # уведомления (notifications/initialized) ответа не ждут
        rid, method = msg["id"], msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": PROTOCOL_VERSION,
                                      "capabilities": {"tools": {"listChanged": False}},
                                      "serverInfo": self.server_info}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tool_specs()}
        elif method == "tools/call" and isinstance(params.get("name"), str):
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return rpc_error(rid, -32602, "arguments must be an object")
            result = await self.call_tool(params["name"], args, params)
        else:
            return rpc_error(rid, -32601, "method not found")
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def rpc_error(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def encode_line(reply: dict[str, Any]) -> str:
    """Строка протокола. Битый Unicode заменяется: иначе запись в stdout упала бы."""
    return json.dumps(reply, ensure_ascii=False).encode("utf-8", "replace").decode() + "\n"


async def serve(connector: StdioTools) -> None:
    """stdio: одна строка — одно сообщение JSON-RPC; вызовы идут параллельно."""
    lock, pending = asyncio.Lock(), set()

    async def answer(msg: Any) -> None:
        reply = await connector.handle(msg)
        if reply is not None:
            async with lock:
                # MCP uses UTF-8 even when the Windows pipe defaults to a legacy code page.
                sys.stdout.buffer.write(encode_line(reply).encode("utf-8"))
                sys.stdout.buffer.flush()

    while line := await asyncio.to_thread(sys.stdin.readline):
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        task = asyncio.create_task(answer(msg))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
