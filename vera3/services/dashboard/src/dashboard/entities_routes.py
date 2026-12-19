"""Машинные адреса «Дублей»: пакетные кнопки, которые остались без экрана.

Экраны (`/entities/duplicates`, слияние, аватарки) переехали в раздел «Вера» пульта
(`console/vera/duplicates.py`); старые адреса перенаправляет `console/legacy_pages.py`.
"""
from __future__ import annotations

import logging
import os

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from vera_shared.redact_view import redact_view

from dashboard.csrf import same_origin_or_403
from dashboard.render import owner_or_auth_error

log = logging.getLogger(__name__)

TELEGRAM_TOOLS_URL = os.environ.get("TELEGRAM_TOOLS_URL",
                                    "http://ingestor-telegram:8000")
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")

router = APIRouter()


@router.post("/entities/merge-email-dupes")
@router.post("/entities/merge-collisions")
async def entities_bulk_merge_retired(request: Request):
    """Массовые слияния убраны: они шли мимо защиты владельца и журнала. Пары с одинаковым
    email/@username теперь в очереди проверки — каждая объединяется там, с предпросмотром и откатом."""
    if (resp := owner_or_auth_error(request)) is not None:
        return resp
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    return RedirectResponse("/entities/duplicates", status_code=303)


@router.post("/entities/roster-sync")
async def entities_roster_sync(request: Request):
    """Молчуны проектных групп → граф: проксируем команду юзерботу
    (tools-сервер, троттлинг и анти-бан — на его стороне)."""
    if (resp := owner_or_auth_error(request)) is not None:
        return resp
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(
                f"{TELEGRAM_TOOLS_URL}/tools/sync_project_rosters",
                headers={"X-Internal-Secret": INTERNAL_SECRET},
            )
        log.info("roster sync trigger: %s %s", r.status_code, redact_view(r.text[:200]))
    except httpx.HTTPError as e:
        log.warning("roster sync trigger failed: %s", e)
    return RedirectResponse("/entities/duplicates", status_code=303)
