"""Owner-only facade for the Broker project limits and the usage report.

No project or admin credentials: the management key and the pool live in `broker_api`."""
from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from dashboard.console import broker_api, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_PATH = "/projects"
_USAGE_PATH = "/usage"
_USAGE_MAX_BYTES = 2_000_000
_UNAVAILABLE = "Управление лимитами пока недоступно. Попробуйте позже."
_UNCONFIRMED = "Не удалось подтвердить результат. Обновите значения."
_WORDS = {403: "Управление лимитами ещё не подключено.", 404: "Проект не найден. Обновите список."}
_LIMIT_WORDS = {
    403: "Доступно только чтение. Изменения не сохранены.",
    404: "Проект не найден. Обновите список.",
    409: "Лимиты уже изменены. Обновите значения перед сохранением.",
    422: "Проверьте лимиты и подтвердите их снятие.",
}
_VERSION = r"^[0-9a-f]{64}$"


class _Project(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    id: int = Field(gt=0)
    name: str
    is_active: bool
    daily_cost_cap_usd: float | None
    monthly_cost_cap_usd: float | None
    total_request_cap: int | None
    total_requests_used: int
    version: str = Field(pattern=_VERSION)


class _Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    version: str = Field(pattern=_VERSION)
    daily_cost_cap_usd: float | None = Field(default=None, ge=0)
    monthly_cost_cap_usd: float | None = Field(default=None, ge=0)
    total_request_cap: int | None = Field(default=None, ge=0, le=2147483647)
    confirm_clear: bool = False


def _checked(name: str, reply: broker_api.Reply, words: dict[int, str] | None = None,
             unavailable: str = _UNAVAILABLE) -> bytes:
    """The body of a 200 or 201; anything else is refused through the common table."""
    if reply.status not in (200, 201):
        if reply.status == 204:
            broker_api.note(name, "bad_reply", reply.status)
        raise broker_api.refusal(reply, words or _WORDS, unavailable)
    return reply.content


@router.get("/projects")
async def broker_projects() -> list[_Project]:
    name = "limits.projects"
    reply = await broker_api.fetch(name, "GET", _PATH, unavailable=_UNAVAILABLE)
    try:
        return TypeAdapter(list[_Project]).validate_json(_checked(name, reply))
    except ValidationError:
        broker_api.note(name, "bad_reply", reply.status)
        raise HTTPException(503, _UNAVAILABLE) from None


@router.get("/usage")
async def broker_usage(response: Response, from_: Annotated[date | None, Query(alias="from")] = None,
                       to: date | None = None) -> dict[str, Any]:
    """Расход всех проектов: пульт сам идёт в Брокер ключом управления.

    Сессия владельца на aib.zapleo.com держится на виджете Telegram того же бота: после смены
    домена бота браузер её не получит. Отчёт не хранится; ключ остаётся на сервере."""
    response.headers["Cache-Control"] = "private, no-store"
    params = {k: v.isoformat() for k, v in (("from", from_), ("to", to)) if v}
    report = await broker_api.call("limits.usage", "GET", _USAGE_PATH, params=params,
                                   words={**_WORDS, 422: "Неверный период."},
                                   unavailable=_UNAVAILABLE, limit=_USAGE_MAX_BYTES)
    if report.get("scope") != "owner":
        broker_api.note("limits.usage", "bad_reply")
        raise HTTPException(503, _UNAVAILABLE)
    return report


@router.post("/projects/{project_id}/limits", dependencies=[Depends(require_same_origin)])
async def broker_project_limits(project_id: Annotated[int, Path(gt=0, le=2**63-1)],
                                body: _Change) -> _Project:
    changes = body.model_dump(exclude_unset=True)
    fields = changes.keys() - {"version", "confirm_clear"}
    if not fields or (any(changes[k] is None for k in fields) and not body.confirm_clear):
        raise HTTPException(422, "Измените лимит и подтвердите снятие ограничения.")
    name = "limits.save"
    reply = await broker_api.fetch(name, "PATCH", f"{_PATH}/{project_id}/limits", body=changes,
                                   unavailable=_UNCONFIRMED)
    content = _checked(name, reply, _LIMIT_WORDS, _UNCONFIRMED)
    try:
        project = _Project.model_validate_json(content)
    except ValidationError:
        project = None
    if project is None or project.id != project_id:
        broker_api.note(name, "bad_reply", reply.status)
        raise HTTPException(503, _UNCONFIRMED)
    return project
