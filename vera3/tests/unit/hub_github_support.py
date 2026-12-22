"""Поддельный GitHub для тестов коннектора `vera/github`: таблица «метод и путь → ответ»."""
from __future__ import annotations

from typing import Any

import httpx
from vera_hub.github_mcp import GithubConnector

TOKEN = "github_pat_" + "A1b2C3d4" * 8
EMAIL = "owner@example.com"
SHA, OLD, NEW = "a" * 40, "b" * 40, "c" * 40
REPO = "/repos/zapleoceo/muai"
OWNER = {"login": "zapleoceo", "email": EMAIL}
MUAI = {"name": "muai", "full_name": "zapleoceo/muai", "private": False,
        "default_branch": "master", "owner": OWNER}
Route = tuple[str, str]


class FakeGithub:
    """Ответ — JSON, `(код, JSON)`, `(код, JSON, заголовки)` или функция от запроса."""

    def __init__(self, routes: dict[Route, Any] | None = None, *, always: Any = None) -> None:
        self.routes = {("GET", REPO): MUAI, ("GET", "/user"): OWNER} | (routes or {})
        self.always = always
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.always
        if answer is None:
            answer = self.routes.get((request.method, request.url.path),
                                     (404, {"message": "Not Found"}))
        if callable(answer):
            return answer(request)
        status, body, headers = (*answer, {})[:3] if isinstance(answer, tuple) else (200, answer, {})
        return httpx.Response(status, headers=headers, **({} if body is None else {"json": body}))

    def sent(self) -> list[Route]:
        return [(r.method, r.url.path) for r in self.requests]

    def writes(self) -> list[Route]:
        return [route for route in self.sent() if route[0] != "GET"]


def connector(fake: FakeGithub, deletable: tuple[str, ...] = ()) -> GithubConnector:
    return GithubConnector(TOKEN, deletable=deletable, transport=httpx.MockTransport(fake))


async def call(conn: GithubConnector, name: str, args: dict[str, Any] | None = None) -> dict:
    reply = await conn.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": args or {}}})
    assert reply is not None
    return reply["result"]


async def ok(fake: FakeGithub, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    result = await call(connector(fake), name, args)
    assert not result["isError"], result["content"][0]["text"]
    return result["structuredContent"]


async def refused(fake: FakeGithub, name: str, args: dict[str, Any] | None = None) -> str:
    result = await call(connector(fake), name, args)
    assert result["isError"]
    return result["content"][0]["text"]
