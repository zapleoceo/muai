"""Коннектор `vera/server`: состояние сервера и закрытый список действий (docs/server-hub.md).

Чтение, перезапуск и откат выполняет служба хоста `vera3-ops` через unix-сокет: своего доступа к docker у
хаба нет. Выкладка идёт через GitHub Actions проекта, то есть через коннектор `vera/github`.
Живёт в процессе хаба: дочернему процессу не достать соседний коннектор.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from vera_shared.redact_view import redact_tree, redact_view

from vera_hub.caller import AGENT_HEADER
from vera_hub.errors import UpstreamError
from vera_hub.stdio_server import StdioTools

COMMAND = ("python", "-m", "vera_hub.server_mcp")
SOCKET = "/run/vera-ops/ops.sock"
MAX_REPLY = 8 << 20
#: Инструмент vera/github: (имя, аргументы, агент) → structuredContent.
Github = Callable[[str, dict[str, Any], str], Awaitable[dict[str, Any]]]

DISPATCH = {"muai": "muai", "aibroker": "AIbroker", "sniffer": "sniffer"}
DEPLOYABLE = (*DISPATCH, "sim")
_DRY = {"type": "boolean", "description": "only say what would be done"}
_SERVICE = {"type": "string", "description": "container name from server_status, e.g. vera3-mcp"}

READ: dict[str, tuple[str, str, dict[str, Any], tuple[str, ...]]] = {
    "server_status": ("status", "Production server: deployed versions of all projects, containers and their "
                      "health, disk, memory, load.", {}, ()),
    "server_logs": ("logs", "End of one service's log; secrets are masked. Databases are not available.",
                    {"service": _SERVICE, "lines": {"type": "integer", "minimum": 1, "maximum": 1000,
                                                    "description": "100 by default"}}, ("service",)),
    "server_db": ("db", "One SELECT over the Office service views of Vera's database: tasks, task_events, "
                  "broker_runs, executors, executor_events, task_dispatch, guards, hub_calls, hub_upstreams, "
                  "hub_agents, migrations. No letters, chats, finances or personal cards. Up to 200 rows. "
                  "Columns: select from information_schema.columns where table_schema = 'office_ro'.",
                  {"sql": {"type": "string"}}, ("sql",)),
    "server_jobs": ("jobs", "Last restarts and rollbacks: who asked, state, output.", {}, ()),
}
WRITE: dict[str, tuple[str, str, dict[str, Any], tuple[str, ...]]] = {
    "server_restart": ("restart", "Restart one service and check its health. Waits for a running deploy. "
                       "Databases cannot be restarted.", {"service": _SERVICE, "dry_run": _DRY}, ("service",)),
    "server_rollback": ("rollback", "Return Vera (muai) to a saved healthy version: the previous one or the "
                        "given commit. Checks health. The next deploy of master brings the code back, so "
                        "revert it there too. Follow the result in server_jobs.",
                        {"commit": {"type": "string"}, "dry_run": _DRY}, ()),
    "server_deploy": ("", "Start the regular deploy of a project's main branch through its GitHub workflow. "
                      "For sim it runs the last main run again.",
                      {"project": {"enum": [*DEPLOYABLE]}, "dry_run": _DRY}, ("project",)),
}
TOOLS = {**READ, **WRITE}


class ServerConnector(StdioTools):
    server_info = {"name": "vera-server", "version": "1.0"}

    def __init__(self, github: Github, socket: str = SOCKET) -> None:
        self._github, self._socket = github, socket

    def tool_specs(self) -> list[dict[str, Any]]:
        return [{"name": name, "description": text,
                 "inputSchema": {"type": "object", "properties": props, "required": [*required],
                                 "additionalProperties": False},
                 "annotations": {"readOnlyHint": name in READ, "destructiveHint": name in WRITE,
                                 "openWorldHint": False}}
                for name, (_, text, props, required) in TOOLS.items()]

    async def _host(self, action: str, args: dict[str, Any], caller: str) -> dict[str, Any]:
        try:
            reader, writer = await asyncio.open_unix_connection(self._socket, limit=MAX_REPLY)
        except OSError:
            raise UpstreamError("down", "the vera3-ops service on the host does not answer") from None
        try:
            writer.write(json.dumps({"action": action, "args": args, "caller": caller}).encode() + b"\n")
            await writer.drain()
            reply = json.loads(await reader.readline() or b'{"error": "the service closed the connection"}')
        finally:
            writer.close()
        if "error" in reply:
            raise ValueError(str(reply["error"]))
        return reply["result"]

    async def _deploy(self, args: dict[str, Any], caller: str) -> dict[str, Any]:
        project = args["project"]
        if project in DISPATCH:
            tool, sent = "workflow_dispatch", {"repo": DISPATCH[project], "workflow": "deploy.yml", "ref": "master"}
        else:
            runs = await self._github("ci_runs", {"repo": project, "branch": "main", "per_page": 20}, caller)
            last = next((run for run in runs.get("items", []) if run.get("event") == "push"
                         and str(run.get("path", "")).endswith("/ci.yml")), None)
            if last is None:
                raise ValueError("sim: no main run to repeat")
            tool, sent = "ci_rerun", {"repo": project, "run_id": last["id"], "failed_only": False}
        if args.get("dry_run"):
            return {"dry_run": True, "tool": f"vera/github {tool}", "arguments": sent}
        return {"project": project, **await self._github(tool, sent, caller)}

    async def call_tool(self, name: str, args: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        caller = str(params.get("caller") or "")
        try:
            if name not in TOOLS:
                raise ValueError(f"unknown tool {name}")
            action, _, props, required = TOOLS[name]
            if args.keys() - props.keys() or set(required) - args.keys():
                raise ValueError(f"arguments: {', '.join(props) or 'none'}")
            if name == "server_deploy":
                if args["project"] not in DEPLOYABLE:
                    raise ValueError("project: " + ", ".join(DEPLOYABLE))
                body = await self._deploy(args, caller)
            else:
                body = await self._host(action, args, caller)
        except ValueError as exc:
            return {"content": [{"type": "text", "text": redact_view(str(exc))}], "isError": True}
        body = redact_tree(body)
        return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                "structuredContent": body, "isError": False}

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        reply = await self.handle({"jsonrpc": "2.0", "id": 1, "method": method,
                                   "params": {**params, "caller": (extra or {}).get(AGENT_HEADER, "")}})
        if reply is None or "error" in reply:
            raise UpstreamError("rpc", "unknown method")
        return reply["result"]

    async def close(self) -> None:
        """Соединение открывается на один вызов, закрывать нечего."""
