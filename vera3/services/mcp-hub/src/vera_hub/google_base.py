"""Shared HTTP reads of a read-only Google connector bound to one property."""
from __future__ import annotations

import json
from typing import Any

import httpx
from vera_shared.hub.google_grant import GoogleReadonly

from vera_hub.errors import UpstreamError
from vera_hub.stdio_server import StdioTools
from vera_hub.upstream_token import OAuthToken


class GoogleReadConnector(StdioTools):
    google: GoogleReadonly

    def __init__(self, http: httpx.AsyncClient, url: str, access: str = "", *,
                 token: OAuthToken | None = None) -> None:
        self.http, self.url, self.access, self.token = http, self.google.check_url(url), access, token

    async def _read(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        title = f"Google {self.google.title.removeprefix('Google ')}"
        access = await self.token.get() if self.token is not None else self.access
        try:
            response = await self.http.request(method, url, headers={"Authorization": f"Bearer {access}"}, json=body,
                                               follow_redirects=False)
            if response.status_code == 401 and self.token is not None:
                access = await self.token.replace(access)
                response = await self.http.request(method, url, headers={"Authorization": f"Bearer {access}"},
                                                   json=body, follow_redirects=False)
        except httpx.RequestError as error:
            raise UpstreamError("down", f"{title} unavailable") from error
        if response.status_code != 200:
            raise UpstreamError("down", f"{title} returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as error:
            raise UpstreamError("down", f"Invalid {title} response") from error
        if not isinstance(data, dict):
            raise UpstreamError("down", f"Invalid {title} response")
        return data

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        reply = await self.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if reply is None or "result" not in reply:
            raise UpstreamError("down", f"Unsupported {self.google.title} MCP request")
        return reply["result"]

    async def close(self) -> None:
        if self.token is not None:
            await self.token.close()


def answer(data: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "structuredContent": data}


def refusal(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}
