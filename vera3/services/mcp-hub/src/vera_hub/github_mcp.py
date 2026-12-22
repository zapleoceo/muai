"""MCP-коннектор GitHub `vera/github` для агентов хаба (Duet, DOT), личный аккаунт `zapleoceo`.

Хаб запускает его stdio-процессом: `python -m vera_hub.github_mcp`. Fine-grained token владельца
приходит переменной `GITHUB_TOKEN` — это секрет апстрима (`auth_kind=env`), он хранится только
зашифрованным в `hub_upstreams` и в ответы не попадает. Адрес API зашит (`github_api.py`).

Инструменты собраны в `github_tools.py`. Удаление репозитория выполняется только для
репозитория, который владелец разрешил по имени строкой `--allow-delete=<repo>` в команде
апстрима (меняется только в админке хаба), и только с `confirm` = `zapleoceo/<repo>`. Без неё
инструмент отвечает отказом и в GitHub не ходит. Разрешение снимается после удаления, но лишь
в памяти процесса: перезапуск вернёт его, поэтому строку владелец потом убирает.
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

from vera_hub.github_api import GithubApi, GithubFailure
from vera_hub.github_args import OWNER, Tool, ToolInputError, ToolRefused, repo_name
from vera_hub.github_shapes import view
from vera_hub.github_tools import ALL_TOOLS

TOKEN_ENV = "GITHUB_TOKEN"
DELETE_FLAG = "--allow-delete"
PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "vera-github", "version": "1.0"}
DEADLINE_S = 50.0  # меньше таймаута апстрима (60 с): агент получает ответ коннектора, а не обрыв
MAX_RESULT = 2_500_000  # байт: ответ идёт дважды (текст и structuredContent), строка хаба — 8 МБ
_TOKEN = re.compile(r"[A-Za-z0-9_.-]{20,1000}")


class GithubConnector:
    """MCP-сервер коннектора без транспорта: `handle(msg)` → ответ или None."""

    def __init__(self, token: str, *, deletable: tuple[str, ...] = (),
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._token = token if _TOKEN.fullmatch(token) else ""
        self._no_token = (f"{TOKEN_ENV} is set but does not look like a GitHub token: store it "
                          "again without spaces or quotes" if token
                          else f"{TOKEN_ENV} is not set for the hub upstream")
        self._deletable = {name.lower() for name in deletable}
        self.tools = {t.name: t for t in ALL_TOOLS}
        self._transport = transport

    def __repr__(self) -> str:
        return (f"GithubConnector(tools={len(self.tools)}, deletable={len(self._deletable)}, "
                f"token={'set' if self._token else 'missing'})")

    def _result(self, data: dict[str, Any], error: bool = False) -> dict[str, Any]:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if self._token and self._token in text:
            # Токен в ответе GitHub не встречается; это страховка, а не путь кода.
            return self._result({"error": "GitHub answer withheld."}, error=True)
        if not error and len(text.encode("utf-8", "replace")) > MAX_RESULT:
            return self._result({"error": "The answer is too large: ask for fewer items with "
                                          "per_page."}, error=True)
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": error}
        if not error:
            result["structuredContent"] = data
        return result

    def _owner_yes(self, tool: Tool, args: dict[str, Any]) -> None:
        if tool.owner_gate and (repo := repo_name(args)).lower() not in self._deletable:
            raise ToolRefused(
                f"The owner has not approved deleting {OWNER}/{repo}. Ask the owner; after their "
                f"explicit yes for this repository they add a separate line '{DELETE_FLAG}={repo}' "
                "to the connector command in the hub admin.")

    async def _run(self, tool: Tool, args: dict[str, Any]) -> dict[str, Any]:
        tool.check(args)
        req = tool.build(args) if tool.build else None
        self._owner_yes(tool, args)
        if not self._token:
            raise ToolRefused(self._no_token)
        async with asyncio.timeout(DEADLINE_S), GithubApi(self._token, self._transport) as api:
            if req is not None:
                return view(tool.view, await api.send(req), args)
            assert tool.run is not None
            data = await tool.run(api, args)
        if tool.owner_gate:
            self._deletable.discard(repo_name(args).lower())  # одно «да» — одно удаление
        return data

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(name)
        if tool is None:
            return self._result({"error": f"unknown tool {name}"}, error=True)
        try:
            return self._result(await self._run(tool, args))
        except ToolInputError as exc:
            return self._result({"error": str(exc)}, error=True)
        except ToolRefused as exc:
            return self._result({"error": str(exc), **exc.details}, error=True)
        except GithubFailure as exc:
            return self._result(exc.answer(tool.permission), error=True)
        except TimeoutError:
            hint = " The change may have been applied: read the state first." if tool.write else ""
            return self._result({"error": "GitHub took too long." + hint}, error=True)
        except Exception as exc:  # без ответа агент ждал бы таймаута хаба; текст может быть чужим
            return self._result({"error": f"Connector error: {type(exc).__name__}"}, error=True)

    async def handle(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or "id" not in msg:
            return None  # уведомления ответа не ждут
        rid, method = msg["id"], msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": PROTOCOL_VERSION,
                                      "capabilities": {"tools": {"listChanged": False}},
                                      "serverInfo": SERVER_INFO}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t.spec() for t in self.tools.values()]}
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


def encode_line(reply: dict[str, Any]) -> str:
    """Строка протокола. Битый Unicode из GitHub заменяется: иначе запись в stdout упала бы."""
    return json.dumps(reply, ensure_ascii=False).encode("utf-8", "replace").decode() + "\n"


async def serve(connector: GithubConnector) -> None:
    """stdio: одна строка — одно сообщение JSON-RPC; вызовы идут параллельно."""
    lock, pending = asyncio.Lock(), set()

    async def answer(msg: Any) -> None:
        reply = await connector.handle(msg)
        if reply is not None:
            async with lock:
                sys.stdout.write(encode_line(reply))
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
    parser = argparse.ArgumentParser(prog="vera_hub.github_mcp", allow_abbrev=False)
    parser.add_argument(DELETE_FLAG, dest="deletable", action="append", default=[],
                        metavar="REPO", help="repository the owner approved for deletion")
    # Форма хаба даёт один аргумент на строку: «--allow-delete X» одной строкой пришло бы целиком,
    # и argparse остановил бы весь коннектор. В имени репозитория пробелов нет.
    raw = sys.argv[1:] if argv is None else argv
    args = parser.parse_args([part for item in raw for part in item.split()])
    names = []
    for name in args.deletable:
        try:
            names.append(repo_name({"repo": name}))
        except ToolInputError:
            parser.error(f"{DELETE_FLAG}: bad repository name")
    asyncio.run(serve(GithubConnector(os.environ.get(TOKEN_ENV, ""), deletable=tuple(names))))


if __name__ == "__main__":
    main()
