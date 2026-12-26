"""Настройки владельца пульта на сервере: положение окон, область, вид доски.

Тема живых обновлений `prefs`: правка на одном устройстве видна на другом без перезагрузки.
Запись условная, если клиент прислал `updated_at` (версию из `versions` в ответе): правка поверх
чужой более поздней не пропадает молча, а получает `409`. Без поля — запись как раньше.
"""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ValidationError
from vera_shared.db.engine import get_session

from dashboard.console import actions, live_repo, prefs_repo, session, window_prefs

MAX_BYTES = 16 * 1024
KEY = r"^[a-z][a-z0-9_.-]{0,63}$"
CHANGED_ELSEWHERE = ("Настройку уже изменили в другой вкладке или на другом устройстве. "
                     "Правка не сохранена: обновите настройки и повторите")

router = APIRouter(prefix="/console/api/prefs", dependencies=[Depends(session.require_console)])


class PrefValue(BaseModel):
    value: Any
    # Версия, по которой клиент сделал правку (`versions[key]`); null — настройки тогда не было.
    updated_at: datetime | None = None


async def read_prefs() -> dict[str, Any]:
    async with get_session() as s:
        values, versions = await prefs_repo.prefs_with_versions(s)
        return {"prefs": values, "versions": versions, "cursor": await live_repo.prefs_version(s)}


@router.get("")
async def get_prefs() -> dict[str, Any]:
    return await read_prefs()


def _naive_utc(moment: datetime | None) -> datetime | None:
    """Версии хранятся без пояса, в UTC; клиент мог прислать ту же метку с поясом."""
    if moment is None or moment.tzinfo is None:
        return moment
    return moment.astimezone(UTC).replace(tzinfo=None)


@router.put("/{key}", dependencies=[Depends(actions.require_same_origin)])
async def put_pref(key: Annotated[str, Path(pattern=KEY)], body: PrefValue) -> dict[str, Any]:
    if len(json.dumps(body.value, ensure_ascii=False).encode()) > MAX_BYTES:
        raise HTTPException(413, "Настройка больше 16 КБ")
    value = body.value
    if key == window_prefs.KEY:
        # окна сливаются по отметкам каждого окна (`window_prefs.merge`): чужая правка не теряется и без версии
        return await put_windows(value)
    async with get_session() as s:
        if "updated_at" in body.model_fields_set:
            if not await prefs_repo.put_pref_seen(s, key, value, _naive_utc(body.updated_at)):
                raise HTTPException(409, CHANGED_ELSEWHERE)
        elif value is None:
            await prefs_repo.delete_pref(s, key)
        else:
            await prefs_repo.put_pref(s, key, value)
        await s.commit()
    return await read_prefs()


async def put_windows(value: Any) -> dict[str, Any]:
    """`null` — сброс; форму проверяет `window_prefs`, запись — условная (`update_pref`)."""
    try:
        parsed = None if value is None else window_prefs.parse(value)
    except (ValidationError, ValueError) as error:
        raise HTTPException(422, "Окна: неверная форма настройки") from error
    now_ms = int(time.time() * 1000)
    async with get_session() as s:
        saved = await prefs_repo.update_pref(
            s, window_prefs.KEY, lambda stored: window_prefs.merge(parsed, stored, now_ms))
    if not saved:
        raise HTTPException(409, "Настройка занята другой записью, повторите")
    return await read_prefs()
