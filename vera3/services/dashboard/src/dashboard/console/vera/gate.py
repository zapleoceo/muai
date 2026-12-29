"""Общие зависимости раздела: чтение — только вход владельца, запись — ещё и тот же источник."""
from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from vera_shared.graph.repo import find_entity_by_alias

from dashboard.auth import OWNER_ID
from dashboard.console import session
from dashboard.console.actions import require_same_origin

PREFIX = "/console/api/vera"
WRITE = [Depends(require_same_origin)]
CLIENT = "console"


async def owner_entity_id() -> int | None:
    return await find_entity_by_alias("telegram", f"user:{OWNER_ID}")


class SafeRoute(APIRoute):
    """Ошибка проверки тела не повторяет присланные значения: в них бывают токены и секреты."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as error:
                problems = [{"loc": [str(part) for part in e.get("loc", ())], "type": e.get("type"),
                             "msg": e.get("msg")} for e in error.errors()]
                return JSONResponse({"detail": problems}, status_code=422)

        return handler


def section_router() -> APIRouter:
    return APIRouter(prefix=PREFIX, route_class=SafeRoute,
                     dependencies=[Depends(session.require_console)])
