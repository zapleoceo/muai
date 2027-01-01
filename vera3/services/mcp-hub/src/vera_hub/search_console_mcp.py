"""Google Search Console reports for the property configured on the Hub connector."""
from __future__ import annotations

from datetime import date
from typing import Any

from vera_shared.hub.search_console import SEARCH_ACCESS

from vera_hub.google_base import GoogleReadConnector, answer, refusal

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


class SearchConsoleConnector(GoogleReadConnector):
    google = SEARCH_ACCESS
    server_info = {"name": "vera-search-console", "version": "1.0"}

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

    async def call_tool(self, name: str, args: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        if name == "site_get" and not args:
            return answer(await self._read("GET", self.url))
        if name == "search_analytics":
            try:
                body = query_body(args)
            except (KeyError, TypeError, ValueError):
                return refusal("Invalid Search Console query")
            return answer(await self._read("POST", f"{self.url}/searchAnalytics/query", body))
        return refusal("Unknown Search Console tool or arguments")
