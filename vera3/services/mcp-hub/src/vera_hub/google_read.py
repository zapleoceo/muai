"""Choose the connector for a read-only Google property."""
from __future__ import annotations

from typing import Any

import httpx
from vera_shared.hub.google_grant import GoogleReadonly

from vera_hub.google_analytics_mcp import AnalyticsConnector
from vera_hub.google_base import GoogleReadConnector
from vera_hub.search_console_mcp import SearchConsoleConnector

_CONNECTORS = (SearchConsoleConnector, AnalyticsConnector)


def google_connector(google: GoogleReadonly, http: httpx.AsyncClient, url: str, access: str = "",
                     **options: Any) -> GoogleReadConnector:
    connector = next(known for known in _CONNECTORS if known.google is google)
    return connector(http, url, access, **options)
