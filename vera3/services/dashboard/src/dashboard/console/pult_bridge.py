"""Internal owner MCP endpoint. No cookies or browser authentication exceptions."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from vera_shared.pult_bridge import MAX_BYTES, PATH, SignedCalls

from dashboard.console.pult_dispatch import console_api

router = APIRouter()
_calls = SignedCalls()


@router.post(PATH, include_in_schema=False)
async def pult_bridge(request: Request) -> JSONResponse:
    signature = request.headers.get("X-Pult-Signature", "")
    length = request.headers.get("content-length", "")
    if not (signature and length.isascii() and length.isdigit()
            and len(length) <= 6 and 0 < int(length) <= MAX_BYTES):
        raise HTTPException(403)
    try:
        actor, payload = _calls.accept(await request.body(), signature)
    except (PermissionError, ValueError, KeyError, TypeError):
        raise HTTPException(403) from None
    try:
        async with asyncio.timeout(120 if payload.get("operation") == "POST agents/assign" else 50):
            result = await console_api().run(actor, payload)
    except (ValueError, KeyError, TypeError):
        result = {"ok": False, "status": 422, "error": "Проверьте параметры в pult_catalog."}
    except Exception as exc:
        logging.getLogger(__name__).warning("Owner MCP failed: %s", type(exc).__name__)
        result = {"ok": False, "status": 503, "error": "Перед повтором проверьте результат."}
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
