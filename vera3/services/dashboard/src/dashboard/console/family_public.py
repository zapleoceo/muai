"""Anonymous GET-only family view and an owner-only review switch, off by default."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from vera_shared import control, family

from dashboard.console import actions, session
from dashboard.console.family_public_projection import public_projection
from dashboard.console.pages import STATIC_DIR

router = APIRouter()
_FLAG = "family_public_read"
_OWNER = [Depends(session.require_console)]
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src data:; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
}


async def _enabled() -> bool:
    return await control.get_control(_FLAG, "0") == "1"


async def _require_public() -> None:
    if not await _enabled():
        raise HTTPException(404, "Ссылка недоступна.", headers=_HEADERS)


async def _current() -> dict[str, list[dict[str, Any]]]:
    return await run_in_threadpool(public_projection, await family.read_tree())


def _review_digest(tree: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(tree, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _page(*, preview: bool) -> HTMLResponse:
    page = (STATIC_DIR / "family-public.html").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("data-preview=\"0\"", f"data-preview=\"{int(preview)}\""), headers=_HEADERS)


@router.get("/console/family-tree", include_in_schema=False, dependencies=[Depends(_require_public)])
async def family_public_page() -> HTMLResponse:
    return _page(preview=False)


@router.get("/console/family-tree/data", include_in_schema=False, dependencies=[Depends(_require_public)])
async def family_public_data() -> JSONResponse:
    return JSONResponse(await _current(), headers=_HEADERS)


@router.get("/console/family-tree-preview", include_in_schema=False, dependencies=_OWNER)
async def family_public_preview_page() -> HTMLResponse:
    return _page(preview=True)


@router.get("/console/family-tree-preview/data", include_in_schema=False, dependencies=_OWNER)
async def family_public_preview_data() -> JSONResponse:
    tree = await _current()
    return JSONResponse({"tree": tree, "review": _review_digest(tree), "enabled": await _enabled()},
                        headers=_HEADERS)


class PublicFamilySetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    review: str = Field(default="", max_length=64)
    confirmed: bool = False


@router.post("/console/api/family-public", include_in_schema=False,
             dependencies=[*_OWNER, Depends(actions.require_same_origin)])
async def family_public_setting(body: PublicFamilySetting) -> dict[str, bool]:
    if body.enabled and (not body.confirmed or body.review != _review_digest(await _current())):
        raise HTTPException(409, "Сначала проверьте актуальный публичный вид и подтвердите открытие.")
    await control.set_control(_FLAG, "1" if body.enabled else "0")
    return {"enabled": body.enabled}
