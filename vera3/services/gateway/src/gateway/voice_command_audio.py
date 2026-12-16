"""PUT /v1/voice/command/{command_id}/audio — WAV голосовой просьбы.

Слушатель шлёт клип после 200 на само поручение (контракт — voice-commands.md,
«Аудиоклип просьбы») со своим токеном `Authorization: Bearer` (VOICE_LISTENER_TOKEN;
не задан — 503). 404 — поручения ещё нет, слушатель повторит позже;
409 — клип не сходится с объявленным или поручение клипа не объявляло;
410 — клип уже удалён (владельцем или по сроку) и заново не пишется;
413 — больше 16 MiB; 422 — не воспроизводимый WAV. Повтор того же клипа — 200.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Path, Request
from pydantic import BaseModel
from vera_shared.voice_command_audio import AUDIO_MAX_BYTES

from gateway.auth import check_voice_listener_token
from gateway.voice_command_audio_service import (
    ClipRejected,
    accept_clip,
    declaration_for,
    read_capped,
    refuse_deleted,
)

log = logging.getLogger(__name__)
router = APIRouter()

AUDIO_UPLOAD_PATH = r"^/v1/voice/command/[A-Za-z0-9_.:-]{1,59}/audio$"


class AudioUploadResult(BaseModel):
    ok: bool
    bytes: int
    deduped: bool = False


@router.put("/v1/voice/command/{command_id}/audio", response_model=AudioUploadResult)
async def upload_voice_command_audio(
    request: Request,
    command_id: str = Path(min_length=1, max_length=59, pattern=r"^[A-Za-z0-9_.:-]+$"),
    authorization: str | None = Header(default=None),
) -> AudioUploadResult:
    check_voice_listener_token(authorization)
    try:
        declared_len = int(request.headers.get("content-length") or 0)
        if declared_len > AUDIO_MAX_BYTES:
            raise ClipRejected(413, f"audio larger than {AUDIO_MAX_BYTES} bytes")
        declared = await declaration_for(command_id)
        await refuse_deleted(command_id)
        content = await read_capped(request.stream(), AUDIO_MAX_BYTES)
        deduped = await accept_clip(command_id, declared, content)
    except ClipRejected as exc:
        log.warning("voice-command audio %s: %d %s", command_id, exc.status, exc.detail)
        raise HTTPException(exc.status, exc.detail) from exc
    log.info("voice-command audio %s: %d байт%s", command_id, len(content),
             ", повтор" if deduped else "")
    return AudioUploadResult(ok=True, bytes=len(content), deduped=deduped)
