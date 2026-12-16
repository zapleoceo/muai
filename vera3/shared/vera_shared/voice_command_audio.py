"""Клип голосовой просьбы: объявление в строке очереди и сами байты (миграция 085).

Объявление (`source["audio"]` строки `voice_command_queue`) пишет
`create_command`; байты приходят отдельным PUT и сверяются с ним. Хранится
объявление в `source`, а не в метаданных события: строку очереди уже читают и
приём клипа, и бот при открытии задачи (`open_help_task` получает `source`),
так что ни лишнего запроса, ни новой колонки.
"""
from __future__ import annotations

import io
import wave
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandAudioRow, VoiceCommandRow
from vera_shared.office.file_repository import RETENTION
from vera_shared.timeutil import utc_naive_now

AUDIO_KEY = "audio"
AUDIO_MAX_BYTES = 16 * 1024 * 1024
WAV_MIME = "audio/wav"
DeleteReason = Literal["owner", "retention"]


@dataclass(frozen=True)
class StoredClip:
    size_bytes: int
    duration_ms: int
    sha256: str
    deleted_at: datetime | None = None
    deleted_reason: str | None = None

    @property
    def deleted(self) -> bool:
        return self.deleted_at is not None


@dataclass(frozen=True)
class VoiceCommandView:
    command: VoiceCommandRow
    event: EventRow | None
    clip: StoredClip | None


def declared_audio(source: dict[str, Any] | None) -> dict[str, Any] | None:
    audio = (source or {}).get(AUDIO_KEY)
    return audio if isinstance(audio, dict) else None


def is_wav(content: bytes) -> bool:
    """A nonempty, playable PCM16 mono clip in the listener's 16 kHz format."""
    if len(content) < 12 or int.from_bytes(content[4:8], "little") != len(content) - 8:
        return False
    try:
        with wave.open(io.BytesIO(content), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                return False
            frames = audio.getnframes()
            if not frames:
                return False
            # Check the final sample without allocating a second full-size PCM buffer.
            audio.setpos(frames - 1)
            return len(audio.readframes(1)) == 2
    except (EOFError, OSError, RuntimeError, wave.Error):
        return False


async def command_source(command_id: str) -> tuple[bool, dict[str, Any] | None]:
    """→ (есть ли поручение, его source)."""
    async with get_session() as s:
        row = (await s.execute(
            select(VoiceCommandRow.source).where(VoiceCommandRow.command_id == command_id)
        )).first()
    return (False, None) if row is None else (True, row[0])


async def stored_clip(command_id: str) -> StoredClip | None:
    async with get_session() as s:
        row = (await s.execute(
            select(VoiceCommandAudioRow.size_bytes, VoiceCommandAudioRow.duration_ms,
                   VoiceCommandAudioRow.sha256, VoiceCommandAudioRow.deleted_at,
                   VoiceCommandAudioRow.deleted_reason, VoiceCommandAudioRow.created_at)
            .where(VoiceCommandAudioRow.command_id == command_id)
        )).first()
    if row is None:
        return None
    expiry = row.created_at + RETENTION
    if row.deleted_at is None and expiry <= utc_naive_now():
        return StoredClip(row.size_bytes, row.duration_ms, row.sha256, expiry, "retention")
    return StoredClip(*row[:-1])


async def save_clip(command_id: str, content: bytes, *, duration_ms: int,
                    sha256: str) -> bool:
    """→ записан ли клип; False — клип этого поручения уже лежит (гонка повторов)."""
    async with get_session() as s:
        s.add(VoiceCommandAudioRow(command_id=command_id, content=content,
                                   mime=WAV_MIME, size_bytes=len(content),
                                   duration_ms=duration_ms, sha256=sha256))
        try:
            await s.commit()
        except IntegrityError:
            await s.rollback()
            return False
    return True


async def tombstone_clip(command_id: str, reason: DeleteReason) -> bool:
    """Байты стираются, строка остаётся надгробием. → был ли живой клип."""
    async with get_session() as s:
        result = await s.execute(
            update(VoiceCommandAudioRow)
            .where(VoiceCommandAudioRow.command_id == command_id,
                   VoiceCommandAudioRow.content.is_not(None))
            .values(content=None, deleted_at=utc_naive_now(), deleted_reason=reason))
        await s.commit()
    return result.rowcount > 0


async def purge_clips_created_before(cutoff: datetime) -> int:
    """Срок хранения: живые клипы старше `cutoff` → надгробие 'retention'. → сколько."""
    async with get_session() as s:
        result = await s.execute(
            update(VoiceCommandAudioRow)
            .where(VoiceCommandAudioRow.content.is_not(None),
                   VoiceCommandAudioRow.created_at <= cutoff)
            .values(content=None, deleted_at=utc_naive_now(), deleted_reason="retention"))
        await s.commit()
    return result.rowcount


async def clip_content(command_id: str) -> bytes | None:
    async with get_session() as s:
        return (await s.execute(
            select(VoiceCommandAudioRow.content)
            .where(VoiceCommandAudioRow.command_id == command_id,
                   VoiceCommandAudioRow.created_at > utc_naive_now() - RETENTION)
        )).scalar_one_or_none()


async def load_command_view(command_id: str) -> VoiceCommandView | None:
    async with get_session() as s:
        command = await s.get(VoiceCommandRow, command_id)
        if command is None:
            return None
        event = None if command.event_id is None else await s.get(EventRow, command.event_id)
    return VoiceCommandView(command, event, await stored_clip(command_id))
