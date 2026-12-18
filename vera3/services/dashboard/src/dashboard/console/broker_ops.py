"""Owner console: Broker subscription sign-ins, unknown holds and the audit log.

A sign-in code goes browser → console → Broker once, where it is sealed to the account's
worker; it is never stored, logged or returned here. The sign-in page address is relayed
only as an https URL and only while the worker waits for the owner.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from dashboard.console import session
from dashboard.console.actions import require_same_origin
from dashboard.console.broker_projects import broker_call

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_ID = Annotated[int, Path(gt=0, le=2**63 - 1)]
_SUBS = "/management/subscriptions"
_READ, _WRITE = "subscriptions:read", "subscriptions:read и subscriptions:write"
_LOGIN_ERRORS = {404: "Аккаунт подписки не найден.",
                 409: "Этот вход уже не ждёт кода. Начните вход заново."}


class _Session(BaseModel):
    id: int
    state: str
    message: str | None
    active: bool
    wants_code: bool
    verify_url: Annotated[str, Field(pattern=r"^https://[^\s\"'<>]+$", max_length=4000)] | None
    updated_at: str | None


class _Account(BaseModel):
    provider: str
    account_id: str
    name: str
    app: str
    email: str | None
    plan: str | None
    state: str
    reason: str
    checked_at: str | None
    session: _Session | None


class _Code(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: SecretStr = Field(min_length=1, max_length=4000)


class _Hold(BaseModel):
    ref: str
    job_id: str
    project_id: int
    project: str
    kind: str
    model: str | None
    amount_usd: float
    since: str | None
    provider_ref: str | None
    aged: bool
    undetermined: bool
    guidance: str


class _Holds(BaseModel):
    age_hours: int
    total_usd: float
    holds: list[_Hold]


class _Entry(BaseModel):
    id: int
    actor: str
    action: str
    target: str | None
    metadata: dict[str, Any]
    ip: str | None
    created_at: str | None


class _Audit(BaseModel):
    entries: list[_Entry]
    next_before: int | None


@router.get("/subscriptions")
async def broker_subscriptions() -> list[_Account]:
    return await broker_call("GET", _SUBS, TypeAdapter(list[_Account]), scopes=_READ)


@router.post("/subscriptions/{provider}/{account_id}/login", dependencies=[Depends(require_same_origin)])
async def broker_login_start(provider: Annotated[str, Path(pattern=r"^[a-z0-9-]{1,32}$")],
                             account_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")]) -> _Session:
    return await broker_call("POST", f"{_SUBS}/{provider}/{account_id}/login", TypeAdapter(_Session),
                             scopes=_WRITE, errors=_LOGIN_ERRORS)


@router.post("/subscriptions/login/{session_id}/code", dependencies=[Depends(require_same_origin)])
async def broker_login_code(session_id: _ID, body: _Code) -> _Session:
    return await broker_call("POST", f"{_SUBS}/login/{session_id}/code", TypeAdapter(_Session),
                             scopes=_WRITE, errors=_LOGIN_ERRORS,
                             json={"code": body.code.get_secret_value()})


@router.post("/subscriptions/login/{session_id}/cancel", dependencies=[Depends(require_same_origin)])
async def broker_login_cancel(session_id: _ID) -> _Session:
    return await broker_call("POST", f"{_SUBS}/login/{session_id}/cancel", TypeAdapter(_Session),
                             scopes=_WRITE, errors={409: "Этот вход уже завершён."})


@router.get("/holds")
async def broker_holds() -> _Holds:
    return await broker_call("GET", "/management/holds", TypeAdapter(_Holds), scopes="runs:read")


@router.get("/audit")
async def broker_audit(before: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
                       actor: Annotated[str, Query(max_length=100)] = "",
                       action: Annotated[str, Query(max_length=50)] = "") -> _Audit:
    params = {k: v for k, v in (("before", before), ("actor", actor.strip()), ("action", action.strip())) if v}
    return await broker_call("GET", "/management/audit", TypeAdapter(_Audit), scopes="audit:read", params=params)
