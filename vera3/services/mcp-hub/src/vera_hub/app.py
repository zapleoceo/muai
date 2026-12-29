"""HTTP-обвязка хаба: `POST /hub/mcp` (MCP Streamable HTTP, stateless, JSON) и `/healthz`."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import time
from collections.abc import AsyncIterator, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.hub.check_request import check_signature
from vera_shared.hub.oauth import hub_challenge
from vera_shared.hub.secrets import HubKeyMissing
from vera_shared.hub.status import hub_status

from vera_hub.agent_tools import agent_route
from vera_hub.auth import AgentAuth
from vera_hub.calls import drain_calls
from vera_hub.catalog import Catalog
from vera_hub.health import check_one, health_loop
from vera_hub.meta import MetaTools
from vera_hub.rpc import INVALID_REQUEST, PARSE_ERROR, HubRpc, error
from vera_hub.upstreams import Registry

MCP_PATH = "/hub/mcp"
STATUS_PATH = "/hub/status"
MAX_REQUEST = 1024 * 1024
_NO_STORE = {"Cache-Control": "no-store"}
_CHALLENGE = {"WWW-Authenticate": hub_challenge(), **_NO_STORE}


def _deny(status: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers=headers or _NO_STORE)


async def _body(request: Request) -> bytes | None:
    """Тело запроса; None — больше MAX_REQUEST, остаток не читается и в память не попадает."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST:
            return None
        body.extend(chunk)
    return bytes(body)


def build_app(registry: Registry | None = None, auth: AgentAuth | None = None,
              background: bool = True,
              meta: Callable[[Registry, Catalog], MetaTools] = MetaTools) -> Starlette:
    reg = registry or Registry()
    catalog = Catalog(reg)
    rpc = HubRpc(reg, catalog, meta(reg, catalog))
    gate = auth or AgentAuth()

    async def mcp_endpoint(request: Request) -> Response:
        # агенты — не браузеры: Origin значит чужую страницу (DNS rebinding, CSRF)
        if request.headers.get("origin"):
            return _deny(403, "browser origins are not allowed")
        agent = await gate.resolve(request.headers.get("authorization"))
        if agent is None:
            return _deny(401, "unauthorized", _CHALLENGE)
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST", **_NO_STORE})
        if (body := await _body(request)) is None:
            return _deny(413, "request too large")
        try:
            msg = json.loads(body)
        except (ValueError, RecursionError):
            return JSONResponse(error(None, PARSE_ERROR, "parse error"), headers=_NO_STORE)
        if isinstance(msg, list):
            return JSONResponse(error(None, INVALID_REQUEST, "batching is not supported"),
                                headers=_NO_STORE)
        reply = await rpc.handle(agent, msg)
        if reply is None:
            return Response(status_code=202, headers=_NO_STORE)
        return JSONResponse(reply, headers=_NO_STORE)

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    # Только внутри сети стека: nginx отдаёт наружу один /hub/mcp. Пульт читает то же из БД.
    async def status(_request: Request) -> JSONResponse:
        return JSONResponse(await hub_status(), headers=_NO_STORE)

    async def check(request: Request) -> JSONResponse:
        uid, at = request.path_params["uid"], request.path_params["at"]
        signature = request.headers.get("X-Hub-Check", "")
        try:
            valid = abs(int(time.time()) - at) <= 30 and hmac.compare_digest(
                signature.encode(), check_signature(uid, at).encode())
        except HubKeyMissing:
            valid = False
        if not valid:
            return _deny(403, "Forbidden")
        if not await check_one(reg, catalog, uid):
            return _deny(404, "Connector unavailable")
        return JSONResponse({"checked": True}, headers=_NO_STORE)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        await init_engine()
        task = (asyncio.create_task(health_loop(reg, catalog))
                if background and os.getenv("VERA_ROLLOUT_BRIDGE") != "1" else None)
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await drain_calls()
            await reg.close()
            await close_engine()

    return Starlette(routes=[
        agent_route(reg, catalog),
        Route(MCP_PATH, mcp_endpoint, methods=["GET", "POST", "DELETE"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route("/internal/check/{uid:int}/{at:int}", check, methods=["POST"]),
        Route(STATUS_PATH, status, methods=["GET"]),
    ], lifespan=lifespan)
