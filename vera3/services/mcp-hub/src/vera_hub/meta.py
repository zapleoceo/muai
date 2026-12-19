"""Обработчики `hub_catalog` и `hub_tools` и сверка прав агента режима каталога."""
from __future__ import annotations

import dataclasses
import json
from collections.abc import Awaitable, Callable
from typing import Any

from vera_shared.db.models_hub import HubAgentRow, HubCategoryRow, HubUpstreamRow
from vera_shared.hub.names import allowed
from vera_shared.hub.repo_agents import agent_rights
from vera_shared.hub.repo_categories import list_categories
from vera_shared.hub.repo_upstreams import list_upstreams

from vera_hub.auth import AgentCtx
from vera_hub.catalog import Catalog, prefixed
from vera_hub.lazy import catalog_view
from vera_hub.upstreams import Registry

Rights = Callable[[int], Awaitable[HubAgentRow | None]]
Helps = Callable[[str], Awaitable[dict[str, list[str]]]]


async def no_helps(_agent: str) -> dict[str, list[str]]:
    return {}


def tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "structuredContent": payload}


class MetaTools:
    def __init__(self, registry: Registry, catalog: Catalog, *, rights: Rights = agent_rights,
                 categories: Callable[[], Awaitable[list[HubCategoryRow]]] = list_categories,
                 rows: Callable[[], Awaitable[list[HubUpstreamRow]]] = list_upstreams,
                 helps: Helps = no_helps) -> None:
        self.registry, self.catalog = registry, catalog
        self._rights, self._categories, self._rows, self._helps = rights, categories, rows, helps

    async def fresh(self, agent: AgentCtx) -> AgentCtx | None:
        """Права из БД на этот вызов; выключенный или удалённый агент — None."""
        row = await self._rights(agent.id)
        if row is None:
            return None
        return dataclasses.replace(agent, allow=tuple(row.allow or ()),
                                   tools_mode=getattr(row, "tools_mode", None) or "full")

    async def hub_catalog(self, agent: AgentCtx) -> dict[str, Any]:
        view = catalog_view(await self._categories(), await self._rows(), agent.allow,
                            await self._helps(agent.name))
        return tool_result(view)

    async def hub_tools(self, agent: AgentCtx, connector: Any) -> dict[str, Any] | None:
        """None — коннектора нет, он выключен или не разрешён: агент не различает эти случаи."""
        project, _, slug = connector.partition("/") if isinstance(connector, str) else ("", "", "")
        up = await self.registry.find(project, slug) if project and slug else None
        if up is None or up.blocker() is not None or not allowed(agent.allow, project, slug):
            return None
        tools = await self.catalog.ensure(up)
        listed = [p for t in tools if (p := prefixed(up, t)) is not None]
        return tool_result({"connector": f"{project}/{slug}", "tools": listed})
