"""Private in-process JSON dispatch. Only explicitly reviewed dashboard operations exist here."""
from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from typing import Any

import httpx
from fastapi import FastAPI
from starlette.routing import compile_path
from vera_shared.office import personal_keepers
from vera_shared.pult_bridge import ACTOR, SEAT, VIA_MCP
from vera_shared.redact_view import redact_tree

from dashboard.console import agent_prompts, session, sniffer
from dashboard.console.mount import mount_console
from dashboard.console.pult_operations import OPERATIONS
from dashboard.console.wait_numbers import hide_numbers

PREFIX = "/console/api/"
PAGE = 32_000
log = logging.getLogger(__name__)


def _schema(value: Any, definitions: dict, seen: tuple = ()) -> Any:
    if isinstance(value, list):
        return [_schema(v, definitions, seen) for v in value]
    if not isinstance(value, dict):
        return value
    if "$ref" in value:
        name = value["$ref"].rsplit("/", 1)[-1]
        if name in definitions and name not in seen:
            return _schema(definitions[name], definitions, (*seen, name))
    return {k: _schema(v, definitions, seen) for k, v in value.items() if k != "title"}


def _parameters(operation: str, spec: dict, definitions: dict) -> dict:
    content = spec.get("requestBody", {}).get("content", {})
    body = content.get("application/json", {}).get("schema")
    custom = {"POST agents/prompts": agent_prompts.Update,
              "POST agents/roles": agent_prompts.RoleUpdate,
              "POST sniffer/agent-settings": sniffer._AgentUpdate,
              "POST sniffer/reject-retry": sniffer._Retry}
    if operation in custom:
        body = custom[operation].model_json_schema()
    if operation == "POST family/{kind}":
        body = {"type": "object", "description": "Запись из GET family с id и rev."}
    if operation == "POST vera/hub/agent":
        body = {**_schema(body, definitions), "required": ["id"]}
    return {"operation": operation, "summary": spec.get("summary"),
            "parameters": _schema(spec.get("parameters", []), definitions),
            "body": _schema(body, definitions)}


def _path_value(value: Any) -> str:
    if type(value) not in (str, int):
        raise ValueError
    segment = str(value)
    if segment in {".", ".."} or not re.fullmatch(r"[\w.@:+,~-]{1,512}", segment):
        raise ValueError
    return segment


def _page(data: Any, offset: int, read: bool) -> dict:
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= PAGE or not read:
        return {"data": data}
    end = min(len(serialized), offset + PAGE)
    return {"json_part": serialized[offset:end], "next_offset": end if end < len(serialized) else None,
            "length": len(serialized)}


class ConsoleAPI:
    def __init__(self) -> None:
        # The public app never shares this override. The signed endpoint is the only caller.
        self._local = FastAPI(docs_url=None, redoc_url=None)
        mount_console(self._local)
        self._local.dependency_overrides[session.require_console] = lambda: None
        schema = self._local.openapi()
        self.entries = {}
        self.routes = []
        for path, methods in schema["paths"].items():
            if not path.startswith(PREFIX):
                continue
            for verb, spec in methods.items():
                method = verb.upper()
                operation = method + " " + path.removeprefix(PREFIX)
                self.routes.append((method, compile_path(path)[0], operation))
                if operation in OPERATIONS:
                    self.entries[operation] = _parameters(
                        operation, spec, schema["components"]["schemas"])

    def _validate(self, data: dict, entry: dict) -> tuple[str, str]:
        operation = entry["operation"]
        verb, template = operation.split(" ", 1)
        params = entry["parameters"]
        path, query = data["path"], data["query"]
        if (set(path) != {p["name"] for p in params if p["in"] == "path"}
                or not set(query) <= {p["name"] for p in params if p["in"] == "query"}
                or (data["body"] is not None and entry["body"] is None)
                or type(data["offset"]) is not int or data["offset"] < 0
                or (data["offset"] and verb != "GET")):
            raise ValueError
        if operation == "POST vera/hub/agent" and not (
                isinstance(data["body"], dict) and type(data["body"].get("id")) is int):
            raise ValueError
        url = PREFIX + template.format_map({k: _path_value(v) for k, v in path.items()})
        # Never let a template parameter select a different, more specific handler.
        actual = next((name for method, pattern, name in self.routes
                       if method == verb and pattern.fullmatch(url)), None)
        if actual != operation:
            raise ValueError
        return verb, url

    async def run(self, actor: str, data: dict) -> dict:
        operation = data.get("operation", "")
        entry = self.entries.get(operation)
        if data.get("kind") == "catalog" and not operation:
            match = data.get("search", "").casefold()
            return {"operations": sorted(op for op in self.entries if match in op.casefold())}
        if entry is None:
            return {"ok": False, "status": 404, "error": "Проверьте операцию в pult_catalog."}
        if data["kind"] == "catalog":
            return entry
        if data["kind"] != "call":
            raise ValueError
        verb, path = self._validate(data, entry)
        origin = session.console_base_url()
        request = httpx.Request(verb, origin + path, params=data["query"], json=data["body"],
                                headers={"Origin": origin})
        log.info("Owner MCP actor=%s operation=%s", actor, operation)
        await personal_keepers.refresh()  # the reads below ask whether this agent runs personal cards
        async with httpx.ASGITransport(app=self._local) as transport:
            marker, caller, seat = VIA_MCP.set(True), ACTOR.set(actor), SEAT.set(data.get("seat"))
            try:
                response = await transport.handle_async_request(request)
                await response.aread()
                readable = response.content and response.headers.get("content-type", "").startswith("application/json")
                result = await hide_numbers(response.json()) if readable else None
            finally:
                VIA_MCP.reset(marker)
                ACTOR.reset(caller)
                SEAT.reset(seat)
        status = response.status_code
        log.info("Owner MCP actor=%s operation=%s status=%s", actor, operation, status)
        if status == 204:
            return {"ok": True, "status": status}
        if (not response.headers.get("content-type", "").startswith("application/json")
                or status >= 500 or response.is_redirect):
            return {"ok": False, "status": status, "error": "Нет ответа от раздела Пульта."}
        if not response.is_success and isinstance(result, dict) and isinstance(result.get("detail"), list):
            result = {"detail": [{k: e[k] for k in ("loc", "type", "msg") if k in e}
                                 for e in result["detail"] if isinstance(e, dict)]}
        return {"ok": response.is_success, "status": status,
                **_page(redact_tree(result), data["offset"], verb == "GET")}


@lru_cache(maxsize=1)
def console_api() -> ConsoleAPI:
    return ConsoleAPI()
