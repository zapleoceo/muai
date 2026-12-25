"""MCP-коннектор Брокера `aib/broker` поверх AIbroker `/management/*`: чтение и управление.

Хаб запускает его stdio-процессом: `python -m vera_hub.broker_mcp [--allow-writes]`. Ключ хаба
приходит переменной `BROKER_MANAGEMENT_KEY` (секрет апстрима, `auth_kind=env`), адрес Брокера
зашит. Ключ отдельный от ключа пульта: в AIbroker это `HUB_MANAGEMENT_*`.

Инструменты: `catalog` и `read` есть всегда, `write` и `run` — с флагом `--allow-writes`. Имя
агента хаб передаёт в `_meta` вызова, Брокер пишет его в свой журнал. Ни один запрос не
повторяется сам: при неясном исходе агент получает `outcome: unknown`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from typing import Any

import httpx

from vera_hub.broker_clean import reason, shape
from vera_hub.broker_ops import Op
from vera_hub.broker_tools import (
    CATALOG,
    READ_TOOLS,
    WRITE_TOOLS,
    Request,
    ToolInputError,
    build,
    catalog,
    find_op,
)
from vera_hub.caller import AGENT_HEADER, caller_of

ORIGIN = "https://aib.zapleo.com"
KEY_ENV = "BROKER_MANAGEMENT_KEY"
WRITES_FLAG = "--allow-writes"
PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "vera-broker", "version": "2.0"}
DEADLINE_S = 50.0  # меньше таймаута апстрима (60 с): агент получает ответ, а не обрыв
MAX_BODY = 4_000_000
_KEY = re.compile(r"[a-f0-9]{64}")

_STATUS_TEXT = {
    401: "Broker refused the hub key (not configured or rotated).",
    403: "Broker refused: the hub key lacks the scope {scope}, or the project may not do this.",
    404: "Not found in Broker (or this Broker build has no such route yet).",
    409: "Broker reports a conflict: read the current state before the next change.",
    422: "Broker rejected the arguments.",
    429: "A limit of the project or of the Broker is reached.",
    503: "Broker management is unavailable.",
}
_UNKNOWN = {
    "write": "The change may have been applied. Read the current state; do not repeat blindly.",
    "run": "The run may have started and may be billed. Do not start a new one: repeat with the "
           "same idempotency_key to get the first job, or look in requests.list.",
}


def _text_result(data: dict[str, Any], error: bool = False) -> dict[str, Any]:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": error}
    if not error:
        result["structuredContent"] = data
    return result


def _failed(op: Op, text: str, *, unclear: bool = False, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"error": text, **extra}
    if unclear and op.kind in _UNKNOWN:
        out |= {"outcome": "unknown", "next": _UNKNOWN[op.kind]}
    return _text_result(out, error=True)


class BrokerConnector:
    """MCP-сервер коннектора без транспорта: `handle(msg)` → ответ или None."""

    def __init__(self, key: str, *, writes: bool = False,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._key = key if _KEY.fullmatch(key or "") else ""
        self.tools = {t.name: t for t in READ_TOOLS + (WRITE_TOOLS if writes else ())}
        self._transport = transport

    def __repr__(self) -> str:
        return f"BrokerConnector(tools={len(self.tools)}, key={'set' if self._key else 'missing'})"

    async def call(self, name: str, args: dict[str, Any], agent: str = "") -> dict[str, Any]:
        if name not in self.tools:
            known = any(t.name == name for t in WRITE_TOOLS)
            return _text_result({"error": "write tools are off for this connector" if known
                                 else f"unknown tool {name}"}, error=True)
        try:
            if name == CATALOG:
                return _text_result(catalog(args, frozenset(self.tools)))
            op = find_op(name, args)
            request = build(op, args)
            offset = args.get("offset", 0)
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ToolInputError("offset: next_offset of the previous answer")
        except ToolInputError as exc:
            return _text_result({"error": str(exc)}, error=True)
        if not self._key:
            return _text_result({"error": f"{KEY_ENV} is not set for the hub upstream"}, error=True)
        try:
            async with asyncio.timeout(DEADLINE_S):
                reply = await self._send(request, agent)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return _failed(op, "Broker is unreachable; nothing was sent.")
        except (httpx.HTTPError, TimeoutError):
            return _failed(op, "Broker did not answer.", unclear=True)
        return self._answer(op, reply, offset)

    async def _send(self, request: Request, agent: str) -> httpx.Response:
        headers = {"X-Console-Key": self._key, **request.headers}
        if agent:
            headers[AGENT_HEADER] = agent
        async with httpx.AsyncClient(
                base_url=ORIGIN, transport=self._transport, trust_env=False,
                follow_redirects=False, timeout=httpx.Timeout(DEADLINE_S, connect=5)) as client:
            return await client.request(request.method, request.path, params=request.query,
                                        json=request.body, headers=headers)

    def _answer(self, op: Op, reply: httpx.Response, offset: int) -> dict[str, Any]:
        status = reply.status_code
        try:
            body = reply.json() if reply.content and len(reply.content) <= MAX_BODY else None
        except ValueError:
            body = None
        if not reply.is_success:
            text = _STATUS_TEXT.get(status, "Broker returned an error.").format(scope=op.scope)
            why = reason(body, self._key)
            # Ответ 5xx мог дать и прокси перед Брокером: выполнено ли действие, неизвестно.
            return _failed(op, text, unclear=status >= 500, status=status,
                           **({"reason": why} if why else {}))
        if status == 204:
            return _text_result({"data": {"done": True}})
        if body is None and reply.content.strip() != b"null":
            text = ("Broker answer is too large." if len(reply.content) > MAX_BODY
                    else "Broker answer has an unexpected shape.")
            return _failed(op, text, unclear=True, status=status)
        return _text_result(shape(body, offset, self._key))

    async def handle(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or "id" not in msg:
            return None  # уведомления (notifications/initialized) ответа не ждут
        rid, method = msg["id"], msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": PROTOCOL_VERSION,
                                      "capabilities": {"tools": {"listChanged": False}},
                                      "serverInfo": SERVER_INFO}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t.view() for t in self.tools.values()]}
        elif method == "tools/call" and isinstance(params.get("name"), str):
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _rpc_error(rid, -32602, "arguments must be an object")
            result = await self.call(params["name"], args, caller_of(params))
        else:
            return _rpc_error(rid, -32601, "method not found")
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


async def serve(connector: BrokerConnector) -> None:
    """stdio: одна строка — одно сообщение JSON-RPC; вызовы идут параллельно."""
    lock, pending = asyncio.Lock(), set()

    async def answer(msg: Any) -> None:
        reply = await connector.handle(msg)
        if reply is not None:
            async with lock:
                # битый Unicode из ответа модели заменяется: иначе запись в stdout упала бы
                line_out = json.dumps(reply, ensure_ascii=False).encode("utf-8", "replace").decode()
                sys.stdout.write(line_out + "\n")
                sys.stdout.flush()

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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="vera_hub.broker_mcp")
    parser.add_argument(WRITES_FLAG, dest="writes", action="store_true",
                        help="expose write and run (off by default)")
    args = parser.parse_args(argv)
    asyncio.run(serve(BrokerConnector(os.environ.get(KEY_ENV, ""), writes=args.writes)))


if __name__ == "__main__":
    main()
