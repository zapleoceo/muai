"""Owner console to Broker route queues: list, statistics, and save checked settings.

Same facade rules as broker_management: the owner session only, the management key stays on the
server, the Broker's own validation is authoritative (its problem list is shown to the owner as text).
"""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import broker_api, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_NAME = Path(pattern=_NAME_PATTERN)
_UNAVAILABLE = "Цепочки пока недоступны. Попробуйте позже."
_READ_PENDING = "Просмотр цепочек ещё не подключён."
_EDIT_PENDING = "Редактирование цепочек включится после выпуска."
_OLD_BROKER = ("Цепочка не сохранена: Брокер ещё не обновлён и требует тип запроса и дедлайн. "
               "Повторите после его выпуска.")
_ERRORS = {404: "Цепочка не найдена. Обновите список.",
           409: "Настройки уже изменились или цепочка закрыта для правок. Обновите список."}


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str = Field(min_length=1, max_length=50)
    model: str | None = Field(default=None, max_length=120)
    tier: Literal["free", "paid"] | None = None
    timeout_ms: int = Field(gt=0, le=3_600_000)
    follow_latest: bool | None = None


class _Save(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    expected_current: int | None = Field(ge=0, le=2**31 - 1)
    op: str = Field(pattern=r"^[0-9a-f]{32}$")
    kind: Literal["request_type", "agent", "system"] | None = None
    # An agent chain leaves both out: the Broker derives them from its steps.
    capability: str | None = Field(default=None, min_length=1, max_length=30)
    steps: list[_Step] = Field(min_length=1, max_length=20)
    deadline_ms: int | None = Field(default=None, gt=0, le=3_600_000)
    max_concurrency: int | None = Field(default=None, gt=0, le=1000)
    budget_usd_day: float | None = Field(default=None, ge=0)
    data_policy: Literal["personal_ok", "no_personal"] = "personal_ok"
    json_required: bool = False
    note: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)


async def _call(name: str, method: str, path: str, body: Any = None, params: dict | None = None,
                *, write: bool = False) -> Any:
    words = {**_ERRORS, 403: _EDIT_PENDING if write else _READ_PENDING}

    def refuse(reply: broker_api.Reply) -> HTTPException:
        if reply.status != 422:
            return broker_api.refusal(reply, words, _UNAVAILABLE)
        if _needs_newer_broker(reply):
            return HTTPException(422, _OLD_BROKER)
        found = _problems(reply)
        return HTTPException(422, "Цепочка не прошла проверку: " + "; ".join(found) if found
                             else "Проверьте поля цепочки.")

    return await broker_api.call("queues." + name, method, path, body, params=params,
                                 unavailable=_UNAVAILABLE, timeout=15, shape=object, refuse=refuse)


def _problems(reply: broker_api.Reply) -> list[str]:
    try:
        detail = reply.json().get("detail")
        return [str(p) for p in detail["problems"]] if isinstance(detail, dict) else []
    except (ValueError, AttributeError, KeyError, TypeError):
        return []


def _needs_newer_broker(reply: broker_api.Reply) -> bool:
    """An older Broker requires the two fields an agent chain no longer sends."""
    try:
        detail = reply.json().get("detail")
        return isinstance(detail, list) and any(
            e.get("type") == "missing" and e["loc"][-1] in ("capability", "deadline_ms") for e in detail)
    except (ValueError, AttributeError, KeyError, TypeError, IndexError):
        return False


async def queue_detail(name: str) -> Any:
    """Read one queue through the scoped Broker client."""
    if not re.fullmatch(_NAME_PATTERN, name):
        raise HTTPException(404, _ERRORS[404])
    return await _call("detail", "GET", f"/queues/{name}")


@router.get("/queues")
async def queues() -> Any:
    return await _call("list", "GET", "/queues")


@router.get("/queues/{name}/stats")
async def queue_stats(name: Annotated[str, _NAME], hours: Annotated[int, Query(ge=1, le=168)] = 24) -> Any:
    return await _call("stats", "GET", f"/queues/{name}/stats", params={"hours": hours})


@router.post("/queues/{name}/save", dependencies=[Depends(require_same_origin)])
async def queue_save(name: Annotated[str, _NAME], body: _Save) -> Any:
    settings = body.model_dump(exclude_none=True)
    settings["expected_current"] = body.expected_current
    return await _call("save", "POST", f"/queues/{name}/save", settings, write=True)
