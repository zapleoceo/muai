"""Подставной сервер MCP со входом OAuth: метаданные, регистрация, вход, смена refresh-токена."""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
from hub_support import FakeUpstream
from vera_shared.hub.upstream_oauth import pkce_challenge

HOST = "mcp.example"
URL = f"https://{HOST}/mcp"
SCOPES = ["offline_access", "user:read", *(f"zone-{i}.write" for i in range(400))]


class FakeOAuth:
    """Токены живут час; каждое обновление меняет оба, старый refresh после этого мёртв."""

    def __init__(self) -> None:
        self.mcp = FakeUpstream(["execute", "whoami"], read_only=frozenset({"whoami"}))
        self.issuer = f"https://{HOST}"
        self.meta: dict[str, Any] = {
            "issuer": self.issuer, "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token", "registration_endpoint": f"{self.issuer}/register",
            "scopes_supported": SCOPES, "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "none"],
            "authorization_response_iss_parameter_supported": True}
        self.resource: dict[str, Any] | None = {"resource": URL, "authorization_servers": [self.issuer]}
        self.registered: list[dict[str, Any]] = []
        self.token_calls: list[dict[str, str]] = []
        self.secrets: set[str] = {"client-secret-LEAK"}
        self.codes: dict[str, dict[str, str]] = {}
        self.access = self.refresh = ""
        self.serial = 0
        self.token_error: httpx.Response | None = None
        self.token_delay = 0.0
        self.expires_in: int | None = 3600
        self.granted = " ".join(SCOPES)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))

    def issue(self) -> dict[str, Any]:
        self.serial += 1
        self.access, self.refresh = f"access-LEAK-{self.serial}", f"refresh-LEAK-{self.serial}"
        self.secrets |= {self.access, self.refresh}
        body = {"access_token": self.access, "refresh_token": self.refresh, "token_type": "bearer",
                "scope": self.granted}
        return body | ({"expires_in": self.expires_in} if self.expires_in else {})

    def approve(self, url: str) -> dict[str, str]:
        """Владелец согласился: параметры возврата для адреса входа."""
        asked = dict(httpx.URL(url).params)
        code = f"code-LEAK-{len(self.codes)}"
        self.codes[code] = asked
        return {"code": code, "state": asked["state"], "iss": self.issuer}

    def grant(self, **over: Any) -> dict[str, Any]:
        body = self.issue()
        return {"access": body["access_token"], "refresh": body["refresh_token"], "scope": self.granted,
                "issued_at": 0, "renew_at": 0, "token_endpoint": self.meta["token_endpoint"], "resource": URL,
                "client": {"id": "client-1", "secret": "client-secret-LEAK", "method": "client_secret_basic"},
                **over}

    async def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_calls.append(form)
        await asyncio.sleep(self.token_delay)
        if self.token_error is not None:
            return self.token_error
        user, _, password = base64.b64decode(request.headers["authorization"][6:]).decode().partition(":")
        if (unquote(user), unquote(password)) != ("client-1", "client-secret-LEAK"):
            return httpx.Response(401, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            asked = self.codes.pop(form["code"], None)
            if not asked or pkce_challenge(form["code_verifier"]) != asked["code_challenge"] \
                    or form["redirect_uri"] != asked["redirect_uri"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
        elif form["refresh_token"] != self.refresh:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "LEAK"})
        assert form["resource"] == URL
        return httpx.Response(200, json=self.issue())

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp" and self.resource:
            return httpx.Response(200, json=self.resource)
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=self.meta)
        if path == "/register":
            self.registered.append(json.loads(request.content))
            return httpx.Response(201, json={"client_id": "client-1", "client_secret": "client-secret-LEAK",
                                             "client_secret_expires_at": 0})
        if path == "/token":
            return await self._token(request)
        if path == "/mcp":
            if request.headers.get("authorization") != f"Bearer {self.access}":
                return httpx.Response(401)
            return await self.mcp(request)
        return httpx.Response(404)
