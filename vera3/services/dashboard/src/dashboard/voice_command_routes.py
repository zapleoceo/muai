"""Голосовая просьба в пульте: распознанный текст и её клип — только владельцу.

Ссылка сюда стоит в задаче комнаты (`voice_help.audio_ref`); вход тот же, что у
карточки события `/events/{id}`: без сессии владельца — на `/login`. Удаление
клипа — POST-форма: владелец и запрос со страницы дашборда (`same_origin_or_403`).
"""
from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from vera_shared.voice_command_audio import (
    WAV_MIME,
    clip_content,
    load_command_view,
    tombstone_clip,
)

from dashboard.csrf import same_origin_or_403
from dashboard.render import _render, owner_or_redirect
from dashboard.voice_command_view import voice_command_page

log = logging.getLogger(__name__)
router = APIRouter()

_PRIVATE = {"Cache-Control": "private, no-store"}


@router.get("/voice/commands/{command_id}", response_class=HTMLResponse)
async def voice_command_card(request: Request, command_id: str):
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    view = await load_command_view(command_id)
    if view is None:
        return HTMLResponse(_render("events", "<h2>Просьба не найдена</h2>"), 404)
    return HTMLResponse(_render("events", voice_command_page(command_id, view)),
                        headers=_PRIVATE)


@router.get("/voice/commands/{command_id}/audio.wav")
async def voice_command_audio(request: Request, command_id: str):
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    content = await clip_content(command_id)
    if content is None:
        return Response("clip not found", status_code=404, headers=_PRIVATE)
    return Response(content, media_type=WAV_MIME, headers=_PRIVATE)


@router.post("/voice/commands/{command_id}/audio/delete")
async def voice_command_audio_delete(request: Request, command_id: str):
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    if await tombstone_clip(command_id, "owner"):
        log.info("voice-command audio %s: deleted by owner", command_id)
    return RedirectResponse(f"/voice/commands/{quote(command_id, safe='')}", status_code=303)
