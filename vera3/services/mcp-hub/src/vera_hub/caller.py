"""Кто вызвал инструмент stdio-апстрима. Заголовков у stdio нет, поэтому хаб кладёт те же
заголовки в `_meta` вызова (место для этого в MCP), а процесс коннектора читает их отсюда.

Модуль без зависимостей: его грузит дочерний процесс коннектора."""
from __future__ import annotations

import re
from typing import Any

AGENT_HEADER = "X-Vera-Hub-Agent"
CALLER_META = "vera.hub/caller"
_AGENT = re.compile(r"[a-z][a-z0-9_-]{1,31}")


def with_caller(params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    return {**params, "_meta": {CALLER_META: headers}}


def caller_of(params: dict[str, Any]) -> str:
    """Имя агента от хаба или пустая строка. Сам агент `_meta` вызова не задаёт: хаб
    собирает параметры апстрима заново."""
    meta = params.get("_meta")
    sent = meta.get(CALLER_META) if isinstance(meta, dict) else None
    name = sent.get(AGENT_HEADER) if isinstance(sent, dict) else None
    return name if isinstance(name, str) and _AGENT.fullmatch(name) else ""
