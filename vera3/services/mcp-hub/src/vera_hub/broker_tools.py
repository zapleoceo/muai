"""Инструменты коннектора `aib/broker`: каталог, чтение, запись, запуск — и сборка запроса.

Операций около пятидесяти, поэтому инструментов четыре, а не пятьдесят: `catalog` описывает
операции из `broker_ops.OPS`, остальные три выполняют их по имени. Чтение, запись и платный
запуск — разные инструменты, чтобы у каждого были свои честные пометки.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from vera_hub.broker_ops import OPS, Kind, Op

CATALOG = "catalog"
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RUN_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class ToolInputError(ValueError):
    """Аргументы инструмента не прошли проверку: до Брокера запрос не идёт."""


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, Any] | None
    body: Any
    headers: dict[str, str]


def _scalar(name: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ToolInputError(f"params.{name}: text, number or true/false")


def find_op(kind: Kind, args: dict[str, Any]) -> Op:
    name = args.get("operation")
    op = OPS.get(name) if isinstance(name, str) else None
    if op is None:
        raise ToolInputError("operation: unknown, see catalog")
    if op.kind != kind:
        raise ToolInputError(f"operation {op.name}: use the tool {op.kind}")
    return op


def build(op: Op, args: dict[str, Any]) -> Request:
    allowed = {"operation", "params"} | ({"offset"} if op.kind == "read" else {"body"})
    if op.kind == "run":
        allowed.add("idempotency_key")
    if extra := set(args) - allowed:
        raise ToolInputError(f"unknown arguments: {', '.join(sorted(extra))}")
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise ToolInputError("params: an object")
    in_path = op.path_params()
    if extra := set(params) - set(in_path) - set(op.query):
        raise ToolInputError(f"unknown params: {', '.join(sorted(map(str, extra)))}")
    path = op.path
    for name in in_path:
        if name not in params:
            raise ToolInputError(f"params.{name} is required")
        value = _scalar(name, params[name])
        if not _SEGMENT.fullmatch(value):
            raise ToolInputError(f"params.{name}: letters, digits, . _ - (up to 128)")
        path = path.replace("{" + name + "}", value)
    query = {k: _scalar(k, v) for k, v in params.items() if k in op.query and v is not None}
    body = args.get("body")
    if body is not None and not isinstance(body, dict):
        raise ToolInputError("body: an object")
    if body is not None and not op.body:
        raise ToolInputError(f"operation {op.name} takes no body")
    if body is None and op.body and not op.body.endswith("optional"):
        raise ToolInputError(f"body is required: {op.body}")
    headers = {}
    if op.kind == "run":
        key = args.get("idempotency_key")
        if not isinstance(key, str) or not _RUN_KEY.fullmatch(key):
            raise ToolInputError("idempotency_key is required: a new one for each new run, "
                                 "1..128 of A-Z a-z 0-9 . _ : -")
        headers["Idempotency-Key"] = key
    return Request(op.method, "/management" + path, query or None, body, headers)


def catalog(args: dict[str, Any], kinds: frozenset[str]) -> dict[str, Any]:
    """Без фильтра — имена и назначение; с `search` — и параметры с телом."""
    search = args.get("search", "")
    if set(args) - {"search"} or not isinstance(search, str):
        raise ToolInputError("catalog takes only search: text")
    ops = [op for op in OPS.values() if op.kind in kinds]
    if not (needle := search.strip().lower()):
        return {"operations": [{"operation": o.name, "tool": o.kind, "about": o.about}
                               for o in ops], "next": "catalog with search shows params and body"}
    found = ([o for o in ops if o.name == needle]  # точное имя — ровно одна операция
             or [o for o in ops if needle in o.name or needle in o.about.lower()])
    return {"operations": [o.view() for o in found]}


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    properties: dict[str, Any]
    required: tuple[str, ...]
    hints: dict[str, bool]

    def view(self) -> dict[str, Any]:
        """Описание инструмента для `tools/list`."""
        return {"name": self.name, "description": self.description,
                "inputSchema": {"type": "object", "properties": self.properties,
                                "required": list(self.required), "additionalProperties": False},
                "annotations": {"title": self.title, **self.hints}}


def _operation(kind: Kind) -> dict[str, Any]:
    return {"type": "string", "enum": [op.name for op in OPS.values() if op.kind == kind]}


_PARAMS = {"type": "object", "description": "path and query parameters by name, see catalog"}
_BODY = {"type": "object", "description": "fields from catalog"}
READ_TOOLS = (
    Tool(CATALOG, "Broker: operations",
         "AI Broker of the owner: list of operations. Pass search (part of a name, e.g. queues, "
         "projects.limits) to see parameters and body before a call. Operations of write and run "
         "need a separate right of the agent: without it these tools are not listed.",
         {"search": {"type": "string"}}, (), {"readOnlyHint": True, "openWorldHint": False}),
    Tool("read", "Broker: read",
         "Read the Broker: spend, calls, health, projects, model chains, models, providers, "
         "subscriptions, results of runs, for all projects. Changes nothing. A long answer comes "
         "as json_part: pass next_offset as offset to get the rest.",
         {"operation": _operation("read"), "params": _PARAMS,
          "offset": {"type": "integer", "minimum": 0}}, ("operation",),
         {"readOnlyHint": True, "openWorldHint": False}),
)
WRITE_TOOLS = (
    Tool("write", "Broker: change",
         "Change the live Broker: projects, limits, model chains, models, provider keys, "
         "sign-ins. Takes effect at once and is journaled under your name. Read the current "
         "state first. If the outcome is unknown, read the state before any repeat.",
         {"operation": _operation("write"), "params": _PARAMS, "body": _BODY}, ("operation",),
         {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
         "openWorldHint": True}),
    Tool("run", "Broker: paid run",
         "Run a model or generate a video or an image at the expense of a project, within its "
         "limits. Returns job_id; read the result with jobs.get. After an unknown outcome do not "
         "start a new run: the same idempotency_key returns the first job. A finished job is kept "
         "for 7 days; later the same key answers 409 and starts nothing.",
         {"operation": _operation("run"), "params": _PARAMS, "body": _BODY,
          "idempotency_key": {"type": "string", "pattern": "^" + _RUN_KEY.pattern + "$"}},
         ("operation", "params", "body", "idempotency_key"),
         {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True,
         "openWorldHint": True}),
)
