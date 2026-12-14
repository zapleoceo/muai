"""Срок хранения клипа голосовой просьбы и надгробие.

Старше VOICE_CLIP_RETENTION_DAYS (30 по умолчанию) — байты стираются, строка
остаётся надгробием 'retention'; свежий клип и текст поручения не трогаются;
повторный проход ничего не меняет. Кривой срок — ERROR в лог и 30 дней.
Клип, удалённый между проверкой и записью, тоже не пишется заново (410).
"""
from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

import pytest
from gateway.voice_command import accept_voice_command
from gateway.voice_command_audio_service import ClipRejected, accept_clip
from sqlalchemy import update
from test_voice_command_audio import CLIP, INSTRUCTION, SECRET, command, declaration
from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandAudioRow
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_clip_retention import (
    DEFAULT_RETENTION_DAYS,
    RETENTION_ENV,
    clip_retention_days,
    purge_expired_clips,
)
from vera_shared.voice_command_audio import (
    clip_content,
    load_command_view,
    save_clip,
    stored_clip,
    tombstone_clip,
)
from voice_help_kit import queue_row


async def _clip(command_id: str, age_days: float) -> None:
    await accept_voice_command(command(command_id, audio=declaration()),
                               x_internal_secret=SECRET)
    await save_clip(command_id, CLIP, duration_ms=4200,
                    sha256=hashlib.sha256(CLIP).hexdigest())
    async with get_session() as s:
        await s.execute(update(VoiceCommandAudioRow)
                        .where(VoiceCommandAudioRow.command_id == command_id)
                        .values(created_at=utc_naive_now() - timedelta(days=age_days)))
        await s.commit()


class TestRetentionDays:
    @pytest.mark.parametrize("raw, days", [(None, 30), ("", 30), ("  ", 30), ("7", 7),
                                           (" 45 ", 45)])
    def test_valid_or_unset(self, monkeypatch, raw, days):
        if raw is None:
            monkeypatch.delenv(RETENTION_ENV, raising=False)
        else:
            monkeypatch.setenv(RETENTION_ENV, raw)
        assert clip_retention_days() == days

    @pytest.mark.parametrize("raw", ["0", "-3", "abc", "1.5"])
    def test_invalid_is_error_and_default(self, raw, caplog):
        with caplog.at_level(logging.ERROR, logger="vera_shared.voice_clip_retention"):
            assert clip_retention_days(raw) == DEFAULT_RETENTION_DAYS
        assert any(r.levelno == logging.ERROR and RETENTION_ENV in r.getMessage()
                   for r in caplog.records)


class TestPurge:
    @pytest.mark.asyncio
    async def test_old_purged_fresh_kept_text_intact_idempotent(self, sqlite_db,
                                                                monkeypatch, caplog):
        monkeypatch.delenv(RETENTION_ENV, raising=False)
        await _clip("vc-old", 31)
        await _clip("vc-new", 29)
        with caplog.at_level(logging.INFO, logger="vera_shared.voice_clip_retention"):
            assert await purge_expired_clips() == 1
        assert "purged: 1" in caplog.text
        old = await stored_clip("vc-old")
        assert old is not None and old.deleted and old.deleted_reason == "retention"
        assert await clip_content("vc-old") is None
        assert await clip_content("vc-new") == CLIP
        view = await load_command_view("vc-old")
        assert view is not None and INSTRUCTION in view.event.content_text
        assert (await queue_row("vc-old")).source["audio"]["bytes"] == len(CLIP)
        stamped = old.deleted_at
        assert await purge_expired_clips() == 0
        assert (await stored_clip("vc-old")).deleted_at == stamped

    @pytest.mark.asyncio
    async def test_owner_tombstone_is_not_overwritten_by_retention(self, sqlite_db):
        await _clip("vc-own", 40)
        assert await tombstone_clip("vc-own", "owner") is True
        assert await tombstone_clip("vc-own", "owner") is False
        assert await purge_expired_clips() == 0
        assert (await stored_clip("vc-own")).deleted_reason == "owner"

    @pytest.mark.asyncio
    async def test_custom_retention(self, sqlite_db, monkeypatch):
        monkeypatch.setenv(RETENTION_ENV, "3")
        await _clip("vc-4d", 4)
        assert await purge_expired_clips() == 1


@pytest.mark.asyncio
async def test_clip_deleted_before_write_is_410(sqlite_db):
    await _clip("vc-race", 0)
    await tombstone_clip("vc-race", "owner")
    with pytest.raises(ClipRejected) as exc:
        await accept_clip("vc-race", declaration(), CLIP)
    assert exc.value.status == 410
    assert await clip_content("vc-race") is None
