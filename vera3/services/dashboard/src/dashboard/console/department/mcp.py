"""Private in-process MCP adapter. Grants and operation IDs come from the worker, never tool arguments."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from mcp import types
from mcp.client import Client
from mcp.server import Server, ServerRequestContext
from vera_shared.redact_view import redact_view

from dashboard.console.department import factories


def _error(status: int, message: str) -> types.CallToolResult:
    return types.CallToolResult(
        is_error=True, content=[types.TextContent(text=redact_view(message))],
        structured_content={"status": status},
    )


def server(request_id: str, *, document_ids: list[str], allowed: list[str],
           scheduled_at: datetime | None = None) -> Server[Any]:
    """One operation, one isolated SDK server. No sockets, global grants or shared client cache."""
    granted = frozenset(allowed)
    documents = list(document_ids)
    tools = {
        tool["id"]: types.Tool(
            name=tool["id"], title=tool["title"], description=tool["title"],
            input_schema=tool["schema"],
            annotations=types.ToolAnnotations(read_only_hint=not tool["write"]),
        )
        for service in factories.catalog() for tool in service["tools"] if tool["id"] in granted
    }

    async def listing(_ctx: ServerRequestContext[Any],
                      _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(tools.values()))

    async def invoke(_ctx: ServerRequestContext[Any],
                     params: types.CallToolRequestParams) -> types.CallToolResult:
        if params.name not in tools:
            return _error(403, "Инструмент не назначен этому агенту")
        try:
            result = await factories.execute(params.name, params.arguments or {}, request_id,
                                             document_ids=documents, scheduled_at=scheduled_at)
        except HTTPException as exc:
            return _error(exc.status_code, str(exc.detail))
        except Exception:
            # The SDK would otherwise return an exception string (possibly a database URL).
            return _error(502, "Не удалось выполнить операцию сервиса")
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(result, ensure_ascii=False))],
            structured_content=result,
        )

    return Server("vera-department", on_list_tools=listing, on_call_tool=invoke)


async def call(tool: str, args: dict[str, Any], request_id: str, *,
               document_ids: list[str], allowed: list[str], scheduled_at: datetime | None = None) -> dict[str, Any]:
    endpoint = server(request_id, document_ids=document_ids, allowed=allowed, scheduled_at=scheduled_at)
    async with Client(endpoint, cache=None) as client:
        result = await client.call_tool(tool, args)
    if result.is_error:
        status = (result.structured_content or {}).get("status", 502)
        message = next((c.text for c in result.content if isinstance(c, types.TextContent)),
                       "Не удалось выполнить инструмент")
        raise HTTPException(status, message)
    if not isinstance(result.structured_content, dict):
        raise HTTPException(502, "Инструмент не вернул данные")
    return result.structured_content
