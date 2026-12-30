"""Same-origin owner console for the dedicated Sniffer MCP grant."""
from __future__ import annotations

import logging
import os
from typing import Annotated, Any, Literal, TypeVar

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import broker_queues, outbound, session
from dashboard.console.actions import require_same_origin

log = logging.getLogger(__name__)
router = APIRouter(
    prefix="/console/api/sniffer",
    dependencies=[Depends(session.require_console)],
)
_HUB = "http://mcp-hub:8000/hub/mcp"
_QUEUE = "agent.sniffer"
_UNAVAILABLE = "Сервис Sniffer недоступен. Обновите раздел позже."
RowId = Annotated[int, Path(ge=1, le=2**63 - 1)]
Payload = TypeVar("Payload", bound=BaseModel)


class _Write(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _AgentOptions(_Write):
    model_config = ConfigDict(str_strip_whitespace=True)
    enabled: bool
    prompt: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    max_turns: int = Field(ge=2, le=8)
    max_calls: int = Field(ge=1, le=12)
    deadline_s: int = Field(ge=1, le=60)


class _AgentUpdate(_AgentOptions):
    expected_version: int = Field(ge=0, le=2**63 - 1)


class _AgentSnapshot(_AgentOptions):
    version: int = Field(ge=0, le=2**63 - 1)
    catalog_mode: Literal["legacy", "shadow", "pilot", "catalog", "listings", "listings_pilot"]
    queue: Literal["agent.sniffer"]


class _Retry(_Write):
    key: str = Field(min_length=1, max_length=256)
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class _Start(_Write):
    phone: str = Field(default="", pattern=r"^(?:\+[0-9]{7,15})?$")


class _Verify(_Write):
    flow_id: str = Field(pattern=r"^[A-Za-z0-9_-]{22}$")
    code: str = Field(default="", pattern=r"^[0-9]{0,10}$")
    password: str = Field(default="", max_length=256)


async def _payload(request: Request, model: type[Payload]) -> dict[str, Any]:
    # Framework-generated validation errors can echo invalid Telegram credentials.
    try:
        parsed = model.model_validate(await request.json())
    except (ValidationError, ValueError):
        raise HTTPException(422, "Проверьте введённые данные.") from None
    return parsed.model_dump()


def _report(tool: str, error: str, status: int | None = None, started: float | None = None) -> None:
    # Ни токена, ни адреса Хаба, ни тела ответа: только инструмент, тип ошибки, код и длительность.
    outbound.note("sniffer call failed", error=error, status=status, started=started, logger=log, tool=tool)


async def _call(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Сбой уже записан в журнал: 503 помечен `outbound.noted`, вызывающий его не повторит."""
    token = os.getenv("SNIFFER_OWNER_HUB_TOKEN", "").strip()
    if not token:
        _report(tool, "NotConfigured")
        raise outbound.noted(HTTPException(503, "Подключение Sniffer к Хабу ещё не настроено."))
    started = outbound.now()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=3), trust_env=False) as client:
            reply = await client.post(
                _HUB,
                headers={"Authorization": f"Bearer {token}",
                         "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": f"sniffer__owner__{tool}", "arguments": arguments or {}}},
            )
            reply.raise_for_status()
            envelope = reply.json()
        result = envelope.get("result") if isinstance(envelope, dict) else None
        data = result.get("structuredContent") if isinstance(result, dict) and not result.get("isError") else None
        if isinstance(data, dict):
            return data
        _report(tool, "InvalidReply", reply.status_code, started)
    except (httpx.HTTPError, ValueError) as exc:
        _report(tool, type(exc).__name__,
                exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None, started)
    raise outbound.noted(HTTPException(503, _UNAVAILABLE))


@router.get("/overview")
async def overview() -> dict[str, Any]:
    return await _call("overview")


@router.get("/inventory")
async def inventory() -> dict[str, Any]:
    return await _call("inventory")


@router.get("/requests/{request_id}")
async def request_detail(request_id: RowId) -> dict[str, Any]:
    return await _call("request_detail", {"request_id": request_id})


@router.get("/users/{user_id}")
async def user_detail(user_id: RowId) -> dict[str, Any]:
    return await _call("user_detail", {"user_id": user_id})


@router.get("/session")
async def session_status() -> dict[str, Any]:
    return await _call("session_status")


def _settings_result(data: dict[str, Any], tool: str) -> dict[str, Any]:
    if data.get("error") == "version_conflict":
        raise HTTPException(409, "Настройки SnifferBot уже изменились. Обновите карточку.")
    if data.get("error") == "invalid_settings":
        raise HTTPException(422, "Проверьте настройки SnifferBot.")
    try:
        return _AgentSnapshot.model_validate(data).model_dump()
    except ValidationError:
        _report(tool, "InvalidReply")
        raise outbound.noted(HTTPException(503, _UNAVAILABLE)) from None


@router.get("/agent-settings")
async def agent_settings() -> dict[str, Any]:
    return _settings_result(await _call("agent_settings"), "agent_settings")


@router.post("/agent-settings", dependencies=[Depends(require_same_origin)])
async def update_agent_settings(request: Request) -> dict[str, Any]:
    # Sniffer is the only source of truth. Never mirror a failed save in Studio.
    options = await _payload(request, _AgentUpdate)
    return _settings_result(await _call("agent_settings_update", options), "agent_settings_update")


@router.get("/chain")
async def chain() -> dict[str, Any]:
    try:
        current = await broker_queues.queue_detail(_QUEUE)
    except HTTPException as error:
        status = "missing" if error.status_code == 404 else "unavailable"
        return {"name": _QUEUE, "status": status}
    row = current.get("queue") if isinstance(current, dict) else None
    row = row if isinstance(row, dict) else current
    if not isinstance(row, dict) or row.get("name") != _QUEUE:
        return {"name": _QUEUE, "status": "unavailable"}
    active = row.get("active_version") is not None if "active_version" in row else None
    result: dict[str, Any] = {"name": _QUEUE, "status": "configured", "active": active}
    try:
        stats = await broker_queues.queue_stats(_QUEUE, hours=24)
    except HTTPException:
        return result
    if isinstance(stats, dict) and stats.get("name") == _QUEUE:
        jobs = stats.get("jobs")
        if type(jobs) is int and jobs >= 0:
            result["jobs_24h"] = jobs
        model = stats.get("last_served_model")
        if isinstance(model, str) and model.strip():
            result["last_served_model"] = model.strip()
    return result


@router.post("/reject-retry", dependencies=[Depends(require_same_origin)])
async def retry_reject(request: Request) -> dict[str, Any]:
    return await _call("reject_retry", await _payload(request, _Retry))


@router.post("/session/start", dependencies=[Depends(require_same_origin)])
async def start_session(request: Request) -> dict[str, Any]:
    return await _call("session_start", await _payload(request, _Start))


@router.post("/session/verify", dependencies=[Depends(require_same_origin)])
async def verify_session(request: Request) -> dict[str, Any]:
    return await _call("session_verify", await _payload(request, _Verify))
