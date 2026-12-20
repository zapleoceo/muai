"""Режим каталога (H2, T1 §18.2 п.4 и §18.3 п.1): три инструмента вместо всех.

Флаг `HUB_CATALOG_MODE` (по умолчанию выключен). Включён — агент с
`hub_agents.tools_mode = catalog` видит в `tools/list` только `hub_catalog`,
`hub_tools`, `hub_call`; выключен — такой агент получает полный список, как раньше.
Права и `enabled` агента режим каталога перечитывает из БД на каждом вызове
(`agent_rights`): снятое право действует со следующего вызова, без 30 с кэша входа.
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from vera_shared.db.models_hub import HubCategoryRow, HubUpstreamRow
from vera_shared.hub.names import allowed
from vera_shared.hub.status import OTHER, connector_state

CATALOG, TOOLS, CALL = "hub_catalog", "hub_tools", "hub_call"
META_NAMES = frozenset({CATALOG, TOOLS, CALL})
MAX_PURPOSE = 64
_ON = ("1", "on", "true", "yes")
_USABLE = ("ok", "down")

META_TOOLS: list[dict[str, Any]] = [
    {"name": CATALOG,
     "description": "Каталог коннекторов владельца по категориям: что умеет каждый, для каких "
                    "тем он прямой источник (direct_for) и что помогало раньше (helps_with). "
                    "Начни с него.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": TOOLS,
     "description": "Описания инструментов одного коннектора из каталога. Запрашивай только у "
                    "того коннектора, который нужен.",
     "inputSchema": {"type": "object", "required": ["connector"], "additionalProperties": False,
                     "properties": {"connector": {"type": "string",
                                                  "description": "id из каталога: проект/коннектор"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": CALL,
     "description": "Вызвать инструмент коннектора по полному имени из hub_tools. purpose — "
                    "коротко, зачем (по нему считаются подсказки helps_with).",
     "inputSchema": {"type": "object", "required": ["name"], "additionalProperties": False,
                     "properties": {"name": {"type": "string"},
                                    "arguments": {"type": "object"},
                                    "purpose": {"type": "string", "maxLength": MAX_PURPOSE}}}},
]


def catalog_mode_on() -> bool:
    return os.environ.get("HUB_CATALOG_MODE", "off").strip().lower() in _ON


def catalog_view(categories: list[HubCategoryRow], rows: list[HubUpstreamRow],
                 allow: Iterable[str],
                 helps: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Только коннекторы, разрешённые агенту и пригодные к вызову. Без задержек и времени
    проверки: каталог входит в неизменную часть промпта и должен быть побайтно стабилен."""
    grants = list(allow)
    groups: dict[str, dict[str, Any]] = {
        c.id: {"id": c.id, "title": c.title, "connectors": []} for c in categories}
    order = [c.id for c in categories]
    for row in sorted(rows, key=lambda r: (r.project, r.slug)):
        state, _ = connector_state(row)
        if state not in _USABLE or not allowed(grants, row.project, row.slug):
            continue
        cid = f"{row.project}/{row.slug}"
        group = groups.get(row.category_id or "")
        if group is None:
            group = groups.setdefault(OTHER["id"], {**OTHER, "connectors": []})
            if OTHER["id"] not in order:
                order.append(OTHER["id"])
        group["connectors"].append({
            "id": cid, "summary": row.summary or row.title or row.slug,
            "direct_for": list(row.direct_for or []), "state": state,
            "tools": row.tool_count, "helps_with": list((helps or {}).get(cid, []))})
    return {"categories": [groups[g] for g in order if groups[g]["connectors"]]}
