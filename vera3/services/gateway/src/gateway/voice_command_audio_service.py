"""Приём клипа голосовой просьбы: сверка с объявлением и запись.

Клип принимается только к поручению, которое его объявило: без объявления
сверять не с чем, а шлюз — не хранилище для любых байтов под секретом.
"""
from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import Any

from vera_shared.voice_command_audio import (
    StoredClip,
    command_source,
    declared_audio,
    is_wav,
    save_clip,
    stored_clip,
)


class ClipRejected(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def declaration_for(command_id: str) -> dict[str, Any]:
    exists, source = await command_source(command_id)
    if not exists:
        raise ClipRejected(404, "voice command not found")
    declared = declared_audio(source)
    if declared is None:
        raise ClipRejected(409, "voice command declared no audio")
    return declared


def _refuse_tombstone(existing: StoredClip | None) -> None:
    if existing is not None and existing.deleted:
        raise ClipRejected(410, "voice clip was deleted and is not stored again")


async def refuse_deleted(command_id: str) -> None:
    """Удалённый клип (надгробие) не принимается заново — ни владельцем, ни по сроку."""
    _refuse_tombstone(await stored_clip(command_id))


async def read_capped(chunks: AsyncIterator[bytes], limit: int) -> bytes:
    """Тело целиком, но не больше `limit`: Content-Length клиент может и соврать."""
    body = bytearray()
    async for chunk in chunks:
        body.extend(chunk)
        if len(body) > limit:
            raise ClipRejected(413, f"audio larger than {limit} bytes")
    return bytes(body)


async def accept_clip(command_id: str, declared: dict[str, Any], content: bytes) -> bool:
    """→ был ли это повтор уже лежащего клипа."""
    if not is_wav(content):
        raise ClipRejected(422, "body is not a playable PCM16 16 kHz mono WAV")
    digest = hashlib.sha256(content).hexdigest()
    if len(content) != declared.get("bytes") or digest != str(declared.get("sha256", "")).lower():
        raise ClipRejected(409, "audio does not match the declared bytes/sha256")
    if await stored_clip(command_id) is None and await save_clip(
            command_id, content, duration_ms=int(declared["duration_ms"]), sha256=digest):
        return False
    existing = await stored_clip(command_id)
    _refuse_tombstone(existing)
    if existing is None or existing.sha256 != digest:
        raise ClipRejected(409, "another clip is already stored for this command")
    return True
