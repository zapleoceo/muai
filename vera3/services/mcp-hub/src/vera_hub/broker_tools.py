"""Инструменты коннектора `aib/broker`: схемы, проверка аргументов, путь в `/management/*`."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class ToolInputError(ValueError):
    """Аргументы инструмента не прошли проверку: до Брокера запрос не идёт."""


def _queue_name(args: dict[str, Any]) -> str:
    name = args.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ToolInputError("name: queue name, lowercase a-z 0-9 . _ - (up to 64)")
    return name


def _int(args: dict[str, Any], key: str, lo: int, hi: int, default: int | None = None) -> int:
    value = args.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise ToolInputError(f"{key}: integer {lo}..{hi}")
    return value


def _day(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    try:
        if isinstance(value, str):
            return date.fromisoformat(value).isoformat()
    except ValueError:
        pass
    raise ToolInputError(f"{key}: date YYYY-MM-DD")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    method: str
    scope: str
    write: bool = False

    def request(self, args: dict[str, Any]) -> tuple[str, dict[str, Any] | None, Any]:
        """(путь, query, тело) для Брокера. Лишние аргументы — ошибка, не тихий пропуск."""
        extra = set(args) - set(self.schema.get("properties", {}))
        if extra:
            raise ToolInputError(f"unknown arguments: {', '.join(sorted(extra))}")
        base = "/management"
        if self.name == "health":
            return f"{base}/health", None, None
        if self.name == "queues":
            return f"{base}/queues", None, None
        if self.name == "queue":
            return f"{base}/queues/{_queue_name(args)}", None, None
        if self.name == "queue_stats":
            hours = _int(args, "hours", 1, 168, 24)
            return f"{base}/queues/{_queue_name(args)}/stats", {"hours": hours}, None
        if self.name == "usage":
            query = {k: v for k in ("from", "to") if (v := _day(args, k))}
            return f"{base}/usage", query or None, None
        if self.name == "queue_activate":
            version = _int(args, "version", 1, 2**31 - 1)
            return f"{base}/queues/{_queue_name(args)}/versions/{version}/activate", None, None
        if self.name == "queue_rollback":
            # `to` обязателен: повтор того же вызова не откатывает дальше, чем просили
            return f"{base}/queues/{_queue_name(args)}/rollback", None, {
                "to": _int(args, "to", 1, 2**31 - 1)}
        raise ToolInputError("unknown tool")

    def view(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.schema}


def _obj(props: dict[str, Any] | None = None, required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props or {}, "required": list(required),
            "additionalProperties": False}


_NAME_PROP = {"type": "string", "pattern": _NAME.pattern, "description": "queue name"}
READ_TOOLS = (
    Tool("health", "Broker providers now: keys usable/cooldown/dead, spend today, calls and "
         "errors in the last hour.", _obj(), "GET", "queues:read"),
    Tool("queues", "All route queues with their versions and steps (active version marked).",
         _obj(), "GET", "queues:read"),
    Tool("queue", "One route queue: versions, steps, rule problems.",
         _obj({"name": _NAME_PROP}, ("name",)), "GET", "queues:read"),
    Tool("queue_stats", "Jobs, per-step share and spend of a queue over the last N hours.",
         _obj({"name": _NAME_PROP, "hours": {"type": "integer", "minimum": 1, "maximum": 168}},
              ("name",)), "GET", "queues:read"),
    Tool("usage", "Broker spend and request counts per project, capability and day for a "
         "period (default: current month). Spend, not remaining balance.",
         _obj({"from": {"type": "string", "format": "date"},
               "to": {"type": "string", "format": "date"}}), "GET", "usage:read"),
)
WRITE_TOOLS = (
    Tool("queue_activate", "Switch a queue to an already saved version (repeat is a no-op).",
         _obj({"name": _NAME_PROP, "version": {"type": "integer", "minimum": 1}},
              ("name", "version")), "POST", "queues:write", write=True),
    Tool("queue_rollback", "Return a queue to an explicit earlier version.",
         _obj({"name": _NAME_PROP, "to": {"type": "integer", "minimum": 1}},
              ("name", "to")), "POST", "queues:write", write=True),
)
