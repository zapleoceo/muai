"""GA4 reports for the property configured on the Hub connector."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from vera_shared.hub.google_analytics import ANALYTICS_ACCESS

from vera_hub.google_base import GoogleReadConnector, answer, refusal

MAX_DIMENSIONS, MAX_METRICS, MAX_ROWS = 9, 10, 10_000
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(:[A-Za-z0-9_]+)?")
_NAMES = {"type": "array", "items": {"type": "string"}, "uniqueItems": True}
FIELDS = {
    "start_date": {"type": "string", "format": "date"},
    "end_date": {"type": "string", "format": "date"},
    "metrics": {**_NAMES, "minItems": 1, "maxItems": MAX_METRICS},
    "dimensions": {**_NAMES, "maxItems": MAX_DIMENSIONS},
    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 100},
    "offset": {"type": "integer", "minimum": 0, "default": 0},
}


def _names(value: Any, low: int, high: int) -> list[dict[str, str]]:
    if not isinstance(value, list) or not low <= len(value) <= high \
            or not all(isinstance(name, str) and _NAME.fullmatch(name) for name in value) \
            or len(value) != len(set(value)):
        raise ValueError("Invalid Google Analytics metrics or dimensions")
    return [{"name": name} for name in value]


def report_body(args: dict[str, Any]) -> dict[str, Any]:
    if args.keys() - FIELDS.keys():
        raise ValueError("Unknown Google Analytics report argument")
    start, end = (date.fromisoformat(args[key]) for key in ("start_date", "end_date"))
    limit, offset = args.get("limit", 100), args.get("offset", 0)
    if start > end or type(limit) is not int or not 1 <= limit <= MAX_ROWS or type(offset) is not int or offset < 0:
        raise ValueError("Invalid Google Analytics dates or pagination")
    return {"dateRanges": [{"startDate": start.isoformat(), "endDate": end.isoformat()}],
            "metrics": _names(args["metrics"], 1, MAX_METRICS),
            "dimensions": _names(args.get("dimensions", []), 0, MAX_DIMENSIONS),
            "limit": str(limit), "offset": str(offset)}


def _field_names(data: dict[str, Any], kind: str) -> list[str]:
    return [item["apiName"] for item in data.get(kind, []) if isinstance(item, dict) and "apiName" in item]


class AnalyticsConnector(GoogleReadConnector):
    google = ANALYTICS_ACCESS
    server_info = {"name": "vera-google-analytics", "version": "1.0"}

    def tool_specs(self) -> list[dict[str, Any]]:
        return [
            {"name": "report_fields", "description": "List dimension and metric names of the configured GA4 property.",
             "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
             "annotations": {"readOnlyHint": True}},
            {"name": "run_report", "description": "Read an aggregated GA4 report of the configured property, for "
             "example metrics sessions, totalUsers, keyEvents by date, country, sessionSourceMedium or landingPage. "
             "Not all names are compatible. Page URLs may be sensitive.",
             "inputSchema": {"type": "object", "properties": FIELDS, "additionalProperties": False,
                             "required": ["start_date", "end_date", "metrics"]},
             "annotations": {"readOnlyHint": True}},
        ]

    async def call_tool(self, name: str, args: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        if name == "report_fields" and not args:
            data = await self._read("GET", f"{self.url}/metadata")
            return answer({kind: _field_names(data, kind) for kind in ("dimensions", "metrics")})
        if name == "run_report":
            try:
                body = report_body(args)
            except (KeyError, TypeError, ValueError):
                return refusal("Invalid Google Analytics report")
            return answer(await self._read("POST", f"{self.url}:runReport", body))
        return refusal("Unknown Google Analytics tool or arguments")
