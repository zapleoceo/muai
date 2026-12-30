"""POST /v1/voice/command — голосовое поручение владельца с ноутбука.

Слушатель ловит кодовую фразу («Вера, мне нужна помощь, …») на дорожке
микрофона, отсекает эхо собеседника и присылает сюда только текст поручения.
Та же аутентификация, что у сессий: ключ слушателя `Authorization: Bearer`
(`check_listener_key`) или, без него, прежний `X-Internal-Secret`; fail-closed.

Шлюз ничего не исполняет сам: пишет событие и строку очереди, а отвечает
владельцу бот (`bot_telegram.voice_worker`). Так ответ идёт ровно тем путём,
что и на текстовое сообщение, а адресат ответа задан в боте и только там.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from vera_shared.listener_device import command_device
from vera_shared.voice_command_audio import AUDIO_MAX_BYTES
from vera_shared.voice_commands import create_command

from gateway.auth import check_internal_secret, check_listener_key

log = logging.getLogger(__name__)
router = APIRouter()

VOICE_TEXT_CHARS = 2_000
PTT_TEXT_CHARS = 12_000


class FragmentLine(BaseModel):
    start: float
    end: float
    text: str = Field(max_length=PTT_TEXT_CHARS)


class AudioDeclaration(BaseModel):
    """Клип просьбы, который слушатель дошлёт PUT-ом (`gateway.voice_command_audio`)."""

    format: Literal["wav"]
    bytes: int = Field(ge=1, le=AUDIO_MAX_BYTES)
    duration_ms: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    lead_ms: int = Field(default=0, ge=0)
    tail_ms: int = Field(default=0, ge=0)


class VoiceCommand(BaseModel):
    """Поручение или «переспроси» (`kind="reprompt"`, поручение пустое).

    `fragment` — реплика с фразой и не больше двух продолжений: весь разговор
    шлюз не принимает и по длине. Поля уверенности — от нового слушателя; без
    них поручение идёт старым путём, только ответом мозга.
    """

    #: ≤ 59 ASCII: кнопка «Да» несёт `vh:y:<command_id>`, а callback_data
    #: в Telegram — не больше 64 байт.
    command_id: str = Field(min_length=1, max_length=59, pattern=r"^[A-Za-z0-9_.:-]+$")
    kind: Literal["command", "reprompt"] = "command"
    instruction: str = Field(default="", max_length=PTT_TEXT_CHARS)
    spoken_at: datetime
    app: str | None = None
    window_title: str | None = None
    session_id: str | None = Field(default=None, max_length=128)
    start: float | None = None
    end: float | None = None
    fragment: list[FragmentLine] = Field(default_factory=list, max_length=4)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    #: Чей голос по мнению слушателя (`command_guard`). None — старый
    #: слушатель: владельцем такое поручение не считается (fail closed).
    guard: Literal["own", "echo", "blind"] | None = None
    #: Версия протокола guard; 2 — guard настоящий вердикт. Нечисло — None.
    guard_version: int | None = None
    doubts: list[str] = Field(default_factory=list, max_length=5)
    #: Без него — старый слушатель или клип не нарезался: поручение то же.
    audio: AudioDeclaration | None = None

    @field_validator("guard_version", mode="before")
    @classmethod
    def _known_version(cls, value: object) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @model_validator(mode="after")
    def _validate_text(self) -> VoiceCommand:
        if self.kind == "command" and not self.instruction.strip():
            raise ValueError("instruction is required for kind=command")
        # PTT sends the whole recording as a single line. This does not establish authorship.
        if self.kind == "command" and self.command_id.startswith("ptt-") and self.audio is not None:
            return self
        if len(self.instruction) > VOICE_TEXT_CHARS:
            raise ValueError("instruction exceeds 2000 characters")
        if any(len(line.text) > VOICE_TEXT_CHARS for line in self.fragment):
            raise ValueError("fragment text exceeds 2000 characters")
        return self


class VoiceCommandResult(BaseModel):
    ok: bool
    event_id: int | None
    deduped: bool = False


@router.post("/v1/voice/command", response_model=VoiceCommandResult)
async def accept_voice_command(
    body: VoiceCommand,
    x_internal_secret: str | None = Header(default=None),
    x_listener_device: Annotated[str | None, Header()] = None,
    request: Request = None,  # type: ignore[assignment]  # FastAPI подставляет всегда
    authorization: Annotated[str | None, Header()] = None,
) -> VoiceCommandResult:
    if not check_listener_key(authorization):
        check_internal_secret(x_internal_secret)
    device = await command_device(
        x_listener_device, await request.body() if request is not None else b"")
    spoken = body.spoken_at.astimezone(UTC).replace(tzinfo=None)
    event_id, deduped = await create_command(
        body.command_id, body.instruction.strip(), spoken,
        app=body.app, window_title=body.window_title, kind=body.kind,
        confidence=body.confidence, doubts=body.doubts, guard=body.guard,
        guard_version=body.guard_version,
        source={"session_id": body.session_id, "start": body.start, "end": body.end},
        device=device,
        fragment=[line.model_dump() for line in body.fragment],
        audio=None if body.audio is None else {
            **body.audio.model_dump(), "sha256": body.audio.sha256.lower()})
    # Текст поручения — только DEBUG: это содержимое сообщения владельца.
    log.info("voice-command: %s (%s, уверенность %s, устройство %s) -> event=%s%s (%d симв.)",
             body.command_id, body.kind, body.confidence, device["state"], event_id,
             ", повтор" if deduped else "", len(body.instruction))
    log.debug("voice-command %s: %s", body.command_id, body.instruction)
    return VoiceCommandResult(ok=True, event_id=event_id, deduped=deduped)
