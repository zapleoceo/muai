"""Настройки ограничителей Офиса для пульта: JSON, только владелец, правки — с той же страницы."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from vera_shared.office.policy.catalog import UnknownGuard
from vera_shared.office.policy.settings import (
    GuardVersionConflict,
    InvalidChange,
    guard_history,
    list_guard_hits,
    list_guards,
    rollback_guard,
    set_guard_mode,
)

from dashboard.csrf import owner_gate, owner_post_gate

router = APIRouter()

OWNER_ACTOR = "owner"
_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Cookie"}


def _json(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=_HEADERS)


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@router.get("/office/guards", response_model=None)
async def office_guards(request: Request) -> JSONResponse:
    if (denied := owner_gate(request)) is not None:
        return denied
    return _json({"schema": 1, "guards": await list_guards()})


@router.get("/office/guards/hits", response_model=None)
async def office_guard_hits(request: Request, guard_key: str | None = None,
                            since: datetime | None = None, limit: int = 50) -> JSONResponse:
    if (denied := owner_gate(request)) is not None:
        return denied
    try:
        return _json({"schema": 1, "hits": await list_guard_hits(guard_key, since, limit)})
    except UnknownGuard:
        return _json({"error": "unknown_guard"}, 404)


@router.get("/office/guards/{guard_key}/history", response_model=None)
async def office_guard_history(request: Request, guard_key: str) -> JSONResponse:
    if (denied := owner_gate(request)) is not None:
        return denied
    try:
        return _json({"schema": 1, "history": await guard_history(guard_key)})
    except UnknownGuard:
        return _json({"error": "unknown_guard"}, 404)


@router.post("/office/guards/{guard_key}", response_model=None)
async def office_guard_set(request: Request, guard_key: str) -> JSONResponse:
    """Тело: {mode, expected_version, reason}; ответ 409 — версия устарела, перечитать."""
    if (denied := owner_post_gate(request)) is not None:
        return denied
    body = await _body(request)
    version = _int(body.get("expected_version"))
    if version is None:
        return _json({"error": "expected_version_required"}, 422)
    return await _apply(set_guard_mode(guard_key, str(body.get("mode", "")),  # type: ignore[arg-type]
                                       expected_version=version, changed_by=OWNER_ACTOR,
                                       reason=str(body.get("reason", ""))))


@router.post("/office/guards/{guard_key}/rollback", response_model=None)
async def office_guard_rollback(request: Request, guard_key: str) -> JSONResponse:
    """Тело: {to_version, expected_version, reason}; откат — новая версия."""
    if (denied := owner_post_gate(request)) is not None:
        return denied
    body = await _body(request)
    target, version = _int(body.get("to_version")), _int(body.get("expected_version"))
    if target is None or version is None:
        return _json({"error": "to_version_and_expected_version_required"}, 422)
    return await _apply(rollback_guard(guard_key, target, expected_version=version,
                                       changed_by=OWNER_ACTOR,
                                       reason=str(body.get("reason", ""))))


async def _apply(change: Any) -> JSONResponse:
    try:
        return _json({"schema": 1, "guard": await change})
    except UnknownGuard:
        return _json({"error": "unknown_guard"}, 404)
    except GuardVersionConflict as e:
        return _json({"error": "version_conflict", "current_version": e.current}, 409)
    except InvalidChange as e:
        return _json({"error": "invalid_change", "detail": str(e)}, 422)
