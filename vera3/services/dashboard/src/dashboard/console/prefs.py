"""Настройки владельца пульта на сервере: положение окон, область, вид доски.

Тема живых обновлений `prefs`: правка на одном устройстве видна на другом без перезагрузки.
"""
from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ValidationError
from vera_shared.db.engine import get_session

from dashboard.console import actions, live_repo, prefs_repo, session, window_prefs

MAX_BYTES = 16 * 1024
KEY = r"^[a-z][a-z0-9_.-]{0,63}$"

router = APIRouter(prefix="/console/api/prefs", dependencies=[Depends(session.require_console)])


class PrefValue(BaseModel):
    value: Any


async def read_prefs() -> dict[str, Any]:
    async with get_session() as s:
        return {"prefs": await prefs_repo.all_prefs(s), "cursor": await live_repo.prefs_version(s)}


@router.get("")
async def get_prefs() -> dict[str, Any]:
    return await read_prefs()


@router.put("/{key}", dependencies=[Depends(actions.require_same_origin)])
async def put_pref(key: Annotated[str, Path(pattern=KEY)], body: PrefValue) -> dict[str, Any]:
    if len(json.dumps(body.value, ensure_ascii=False).encode()) > MAX_BYTES:
        raise HTTPException(413, "Настройка больше 16 КБ")
    value = body.value
    if key == window_prefs.KEY and value is not None:
        try:
            parsed = window_prefs.parse(value)
        except (ValidationError, ValueError) as error:
            raise HTTPException(422, "Окна: неверная форма настройки") from error
        value = parsed.model_dump()
    async with get_session() as s:
        if value is None:
            await prefs_repo.delete_pref(s, key)
        elif key != window_prefs.KEY or window_prefs.is_newer_or_same(
                parsed, (await prefs_repo.get_pref(s, key))):
            await prefs_repo.put_pref(s, key, value)
        await s.commit()
    return await read_prefs()
