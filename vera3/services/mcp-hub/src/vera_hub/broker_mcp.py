"""Тонкий MCP-коннектор Брокера `aib/broker` поверх AIbroker `/management/*` (T1 §18.2).

Хаб запускает его stdio-процессом: `python -m vera_hub.broker_mcp`. Ключ управления хаба
приходит переменной `BROKER_MANAGEMENT_KEY` (секрет апстрима, `auth_kind=env`), адрес Брокера
зашит. Ключ отдельный от ключа пульта: в AIbroker это `HUB_MANAGEMENT_*`, и ему выдаются только
`usage:read` и `queues:read`.

Инструменты чтения: здоровье провайдеров, список очередей, одна очередь, статистика очереди,
расход. Инструменты записи (включить версию очереди, откатить очередь) в `tools/list` не
попадают и не вызываются, пока в команде апстрима нет флага `--allow-writes` — по умолчанию его
нет. Флаг меняет только владелец в админке хаба; права ключа в Брокере — вторая, отдельная
граница.

Ответы Брокера проходят через белые списки полей (`SHAPES`): наружу уходят только известные
поля, строки и списки урезаны. Текст ошибок — свой, тело ответа Брокера агенту не попадает.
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

from vera_hub.broker_shapes import SHAPES, shape
from vera_hub.broker_tools import READ_TOOLS, WRITE_TOOLS, ToolInputError

ORIGIN = "https://aib.zapleo.com"
KEY_ENV = "BROKER_MANAGEMENT_KEY"
WRITES_FLAG = "--allow-writes"
PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "vera-broker", "version": "1.0"}
MAX_BODY = 2_000_000
_KEY = re.compile(r"[a-f0-9]{64}")

_STATUS_TEXT = {
    401: "Broker refused the hub key (not configured or rotated).",
    403: "The hub key lacks the Broker scope for this tool.",
    404: "Not found in Broker (or this Broker build has no such route yet).",
    409: "Broker reports a conflict; read the queue again before retrying.",
    422: "Broker rejected the arguments.",
    503: "Broker management is unavailable.",
}


def _problems(reply: httpx.Response) -> list[str]:
    """Нарушенные правила очереди из 422 (тексты правил Брокера, не ответы провайдеров)."""
    try:
        detail = reply.json().get("detail")
    except (ValueError, AttributeError):
        return []
    found = shape(detail.get("problems") if isinstance(detail, dict) else None, ["str"])
    return (found or [])[:20]


def _text_result(data: Any, error: bool = False) -> dict[str, Any]:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": error}
    if isinstance(data, dict) and not error:
        result["structuredContent"] = data
    return result


class BrokerConnector:
    """MCP-сервер коннектора без транспорта: `handle(msg)` → ответ или None."""

    def __init__(self, key: str, *, writes: bool = False,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._key = key if _KEY.fullmatch(key or "") else ""
        self.tools = {t.name: t for t in READ_TOOLS + (WRITE_TOOLS if writes else ())}
        self._transport = transport

    def __repr__(self) -> str:
        return f"BrokerConnector(tools={len(self.tools)}, key={'set' if self._key else 'missing'})"

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(name)
        if tool is None:
            known = any(t.name == name for t in WRITE_TOOLS)
            return _text_result({"error": "write tools are off for this connector" if known
                                 else f"unknown tool {name}"}, error=True)
        try:
            path, query, body = tool.request(args)
        except ToolInputError as exc:
            return _text_result({"error": str(exc)}, error=True)
        if not self._key:
            return _text_result({"error": f"{KEY_ENV} is not set for the hub upstream"}, error=True)
        try:
            async with httpx.AsyncClient(
                    base_url=ORIGIN, transport=self._transport, trust_env=False,
                    follow_redirects=False, timeout=httpx.Timeout(20, connect=5),
                    headers={"X-Console-Key": self._key}) as client:
                reply = await client.request(tool.method, path, params=query, json=body)
        except httpx.HTTPError:
            return _text_result({"error": "Broker did not answer."}, error=True)
        if reply.status_code != 200:
            out: dict[str, Any] = {"error": _STATUS_TEXT.get(reply.status_code,
                                                             "Broker returned an error."),
                                   "status": reply.status_code}
            if reply.status_code == 422 and (found := _problems(reply)):
                out["problems"] = found
            return _text_result(out, error=True)
        if len(reply.content) > MAX_BODY:
            return _text_result({"error": "Broker answer is too large."}, error=True)
        try:
            data = shape(reply.json(), SHAPES["queue" if tool.write else name])
        except ValueError:
            data = None
        if data is None:
            return _text_result({"error": "Broker answer has an unexpected shape."}, error=True)
        return _text_result({"items": data} if isinstance(data, list) else data)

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
            result = await self.call(params["name"], args)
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
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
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
                        help="expose queue write tools (off by default)")
    args = parser.parse_args(argv)
    asyncio.run(serve(BrokerConnector(os.environ.get(KEY_ENV, ""), writes=args.writes)))


if __name__ == "__main__":
    main()
