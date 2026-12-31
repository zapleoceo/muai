"""Google Search Console reports for the property configured on the Hub connector."""
from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
from vera_shared.hub.search_console import property_url

from vera_hub.errors import UpstreamError
from vera_hub.stdio_server import StdioTools
from vera_hub.upstream_token import OAuthToken

DIMENSIONS = ("date", "country", "device", "page", "query")
FIELDS = {
    "start_date": {"type": "string", "format": "date"},
    "end_date": {"type": "string", "format": "date"},
    "dimensions": {"type": "array", "items": {"type": "string", "enum": list(DIMENSIONS)},
                   "uniqueItems": True},
    "row_limit": {"type": "integer", "minimum": 1, "maximum": 25000, "default": 100},
    "start_row": {"type": "integer", "minimum": 0, "default": 0},
}


def query_body(args: dict[str, Any]) -> dict[str, Any]:
    if args.keys() - FIELDS.keys():
        raise ValueError("Unknown Search Console query argument")
    start, end = (date.fromisoformat(args[key]) for key in ("start_date", "end_date"))
    dimensions = args.get("dimensions", [])
    limit, offset = args.get("row_limit", 100), args.get("start_row", 0)
    if start > end or not isinstance(dimensions, list) or not all(d in DIMENSIONS for d in dimensions):
        raise ValueError("Invalid Search Console dates or dimensions")
    if len(dimensions) != len(set(dimensions)) or type(limit) is not int or not 1 <= limit <= 25000 \
            or type(offset) is not int or offset < 0:
        raise ValueError("Invalid Search Console dimensions or pagination")
    return {"startDate": start.isoformat(), "endDate": end.isoformat(), "dimensions": dimensions,
            "rowLimit": limit, "startRow": offset}


class SearchConsoleConnector(StdioTools):
    server_info = {"name": "vera-search-console", "version": "1.0"}

    def __init__(self, http: httpx.AsyncClient, url: str, access: str = "", *,
                 token: OAuthToken | None = None) -> None:
        self.http, self.url, self.access, self.token = http, property_url(url), access, token

    def tool_specs(self) -> list[dict[str, Any]]:
        return [
            {"name": "site_get", "description": "Read access metadata of the configured property.",
             "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
             "annotations": {"readOnlyHint": True}},
            {"name": "search_analytics", "description": "Read Search Analytics of the configured property. "
             "Search terms and page URLs may be sensitive. The provider can limit results to top rows.",
             "inputSchema": {"type": "object", "properties": FIELDS, "additionalProperties": False,
                             "required": ["start_date", "end_date"]},
             "annotations": {"readOnlyHint": True}},
        ]

    async def _read(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        access = await self.token.get() if self.token is not None else self.access
        try:
            response = await self.http.request(method, url, headers={"Authorization": f"Bearer {access}"}, json=body,
                                               follow_redirects=False)
            if response.status_code == 401 and self.token is not None:
                access = await self.token.replace(access)
                response = await self.http.request(method, url, headers={"Authorization": f"Bearer {access}"},
                                                   json=body, follow_redirects=False)
        except httpx.RequestError as error:
            raise UpstreamError("down", "Google Search Console unavailable") from error
        if response.status_code != 200:
            raise UpstreamError("down", f"Google Search Console returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as error:
            raise UpstreamError("down", "Invalid Google Search Console response") from error
        if not isinstance(data, dict):
            raise UpstreamError("down", "Invalid Google Search Console response")
        return data

    async def call_tool(self, name: str, args: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        if name == "site_get" and not args:
            data = await self._read("GET", self.url)
        elif name == "search_analytics":
            try:
                body = query_body(args)
            except (KeyError, TypeError, ValueError):
                return {"content": [{"type": "text", "text": "Invalid Search Console query"}], "isError": True}
            data = await self._read("POST", f"{self.url}/searchAnalytics/query", body)
        else:
            return {"content": [{"type": "text", "text": "Unknown Search Console tool or arguments"}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                "structuredContent": data}

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        reply = await self.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if reply is None or "result" not in reply:
            raise UpstreamError("down", "Unsupported Search Console MCP request")
        return reply["result"]

    async def close(self) -> None:
        if self.token is not None:
            await self.token.close()
