"""An ASGI Threads server with no external network or real credentials."""
from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from vera_shared.threads.api import APP_ID, SCOPES


class ThreadsServer:
    def __init__(self) -> None:
        self.app = FastAPI()
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.status = "FINISHED"
        self.failure = ""
        self.on_refresh: Any = None
        self.on_exchange: Any = None
        self.scopes = list(SCOPES)
        self.app.add_api_route("/{path:path}", self.handle, methods=["GET", "POST", "DELETE"])

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app))

    async def handle(self, request: Request, path: str) -> JSONResponse:
        values = dict(request.query_params)
        values.update({k: v[0] for k, v in parse_qs((await request.body()).decode()).items()})
        self.calls.append((request.method, "/" + path, values))
        if self.failure == path:
            return JSONResponse({"error": {"message": "SECRET-TOKEN", "code": 190}}, status_code=400)
        if path == "oauth/access_token":
            if values.get("grant_type") == "client_credentials":
                return JSONResponse({"access_token": "app-token"})
            return JSONResponse({"access_token": "short-token", "user_id": "42"})
        if path == "access_token":
            if self.on_exchange:
                await self.on_exchange()
            return JSONResponse({"access_token": "long-token", "expires_in": 5184000})
        if path == "refresh_access_token":
            if self.on_refresh:
                await self.on_refresh()
            return JSONResponse({"access_token": "renewed-token", "expires_in": 5184000})
        if path == "debug_token":
            return JSONResponse({"data": {"is_valid": True, "app_id": APP_ID, "scopes": self.scopes}})
        if path == "v1.0/me":
            return JSONResponse({"id": "42", "username": "test-owner"})
        if path == "v1.0/me/threads" and request.method == "GET":
            return JSONResponse({"data": [{"id": str(i), "text": f"Post {i}"} for i in range(3, 0, -1)],
                                 "paging": {"next": "https://graph.threads.net/?access_token=long-token",
                                            "cursors": {"after": "next-page"}}})
        if path == "v1.0/me/threads" and request.method == "POST":
            return JSONResponse({"id": str(100 + len(self.calls))})
        if path == "v1.0/me/threads_publish":
            return JSONResponse({"id": "999"})
        if path.endswith("/insights"):
            return JSONResponse({"data": [{"name": "views", "values": [{"value": 10}]}]})
        if request.method == "DELETE" or path.endswith("/manage_reply"):
            return JSONResponse({"success": True})
        if path.startswith("v1.0/") and path.removeprefix("v1.0/").isdigit():
            return JSONResponse({"status": self.status})
        return JSONResponse({"data": []})
