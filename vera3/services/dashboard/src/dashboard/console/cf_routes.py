"""Подключение Cloudflare из пульта: владелец, тот же сайт; токен — только внутрь."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request

from dashboard.console import cf_connect, session
from dashboard.console.actions import require_same_origin
from dashboard.console.sites_contracts import CfConnection

PATH = "/sites/cloudflare"
router = APIRouter(prefix="/console/api", dependencies=[
    Depends(session.require_console), Depends(require_same_origin)])


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme.lower())
    except ValueError:
        return None
    if not parts.hostname or port is None or parts.path not in ("", "/"):
        return None
    return parts.scheme.lower(), parts.hostname.lower(), port


def require_console_origin(request: Request) -> None:
    """Секрет меняется только со страницы пульта: Origin обязан совпасть по схеме, хосту и порту.

    Sec-Fetch-Site здесь не учитывается: он не должен разрешать противоречащий Origin.
    """
    sent = request.headers.get("origin")
    trusted = _origin_key(session.console_base_url())
    if not sent or trusted is None or _origin_key(sent) != trusted:
        raise HTTPException(403, "cross-origin request refused")


async def _token_field(request: Request) -> Any:
    # тело читается вручную: ошибка валидации FastAPI вернула бы введённое значение в ответе
    try:
        body = await request.json()
    except ValueError:
        return None
    return body.get("token") if isinstance(body, dict) else None


@router.get(PATH, response_model=CfConnection)
async def cloudflare_status() -> CfConnection:
    return await cf_connect.status()


@router.post(PATH, response_model=CfConnection, dependencies=[Depends(require_console_origin)])
async def cloudflare_connect(request: Request) -> CfConnection:
    try:
        return await cf_connect.connect(await _token_field(request))
    except cf_connect.ConnectRefused as refused:
        raise HTTPException(refused.status, refused.message) from None


@router.delete(PATH, response_model=CfConnection, dependencies=[Depends(require_console_origin)])
async def cloudflare_disconnect() -> CfConnection:
    return await cf_connect.disconnect()
