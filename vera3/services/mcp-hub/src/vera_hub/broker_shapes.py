"""Белые списки полей ответов AIbroker `/management/*` для коннектора `aib/broker`.

Наружу уходят только известные поля нужного типа; строки и списки урезаны. Новое поле в ответе
Брокера (например, текст ошибки провайдера) агенту не попадёт, пока его не впишут сюда.
"""
from __future__ import annotations

from typing import Any

MAX_STR = 200
MAX_ITEMS = 200

# Белые списки полей ответа. "int" | "num" | "str" | "bool" | {поле: схема} | [схема] |
# ("map", схема) — словарь с произвольными ключами-строками.
_STEP = {"provider": "str", "model": "str", "tier": "str", "timeout_ms": "int"}
_VERSION = {"version": "int", "status": "str", "capability": "str", "steps": [_STEP],
            "deadline_ms": "int", "run_deadline_ms": "int", "max_concurrency": "int", "budget_usd_day": "num",
            "data_policy": "str", "json_required": "bool", "created_at": "str",
            "problems": ["str"]}
_QUEUE = {"name": "str", "kind": "str", "active_version": "int", "versions": [_VERSION]}
_METRICS = {"requests": "int", "jobs": "int", "jobs_done": "int", "calls": "int",
            "cost_usd": "num", "tokens_in": "int", "tokens_out": "int",
            "cache_read_tokens": "int", "cache_hit_ratio": "num",
            "subscription_runs": "int", "subscription_done": "int"}
SHAPES: dict[str, Any] = {
    "health": {"providers": ("map", {"keys": "int", "usable": "int", "cooldown": "int",
                                     "dead": "int", "spend_today_usd": "num",
                                     "calls_1h": "int", "errors_1h": "int"})},
    "queues": [_QUEUE],
    "queue": _QUEUE,
    "queue_stats": {"name": "str", "hours": "int", "jobs": "int", "spend_usd": "num",
                    "answered": [{"step": "str", "count": "int", "share": "num"}],
                    "attempts": [{"step": "str", "outcomes": ("map", "int")}]},
    "usage": {"from": "str", "to": "str", "currency": "str",
              "coverage": ("map", {"first": "str", "last": "str"}), "total": _METRICS,
              "by_project": [{"project": "str", **_METRICS}],
              "by_capability": [{"capability": "str", **_METRICS}],
              "by_day": [{"day": "str", **_METRICS}]},
}


def shape(value: Any, spec: Any) -> Any:
    """Только поля из белого списка нужного типа; всё прочее отбрасывается."""
    if spec == "str":
        return value[:MAX_STR] if isinstance(value, str) else None
    if spec == "bool":
        return value if isinstance(value, bool) else None
    if spec == "int":
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if spec == "num":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        return value if ok else None
    if isinstance(spec, list):
        if not isinstance(value, list):
            return None
        return [x for x in (shape(v, spec[0]) for v in value[:MAX_ITEMS]) if x is not None]
    if isinstance(spec, tuple):
        if not isinstance(value, dict):
            return None
        return {k[:MAX_STR]: x for k, v in list(value.items())[:MAX_ITEMS]
                if isinstance(k, str) and (x := shape(v, spec[1])) is not None}
    if not isinstance(value, dict):
        return None
    return {k: x for k, sub in spec.items() if (x := shape(value.get(k), sub)) is not None}
