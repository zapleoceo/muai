"""Клип голосовой просьбы: объявление в поручении, PUT в шлюз, ссылка в задаче.

Закрепляем контракт со слушателем: PUT только с `Authorization: Bearer`
токена слушателя (не X-Internal-Secret; токена на сервере нет — 503), 404 пока
поручения нет, 413 больше 16 MiB (не читая тело целиком), 422 не RIFF/WAVE,
409 не сходится с объявлением, 410 клип уже удалён, повтор того же клипа — 200.
Задача из просьбы с объявленным клипом несёт ссылку на страницу пульта, без
клипа — нет.
"""
from __future__ import annotations

import asyncio
import hashlib
import struct
from datetime import UTC, datetime

import httpx
import pytest
from gateway.app import create_app
from gateway.config import get_settings
from gateway.voice_command import VoiceCommand, accept_voice_command
from gateway.voice_command_audio_service import ClipRejected, read_capped
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandAudioRow
from vera_shared.room.task_refs import validate_refs
from vera_shared.voice_command_audio import (
    AUDIO_MAX_BYTES,
    clip_content,
    load_command_view,
    tombstone_clip,
)
from vera_shared.voice_help.room_intake import open_help_task
from voice_help_kit import ROOM, queue_row, tasks_in

SECRET = "test-internal-secret"
TOKEN = "test-voice-listener-token"
INSTRUCTION = "посмотри логи деплоя"


def wav(pcm: bytes = b"\x00\x01" * 800) -> bytes:
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16)
    data = b"data" + struct.pack("<I", len(pcm)) + pcm
    return b"RIFF" + struct.pack("<I", 4 + len(fmt) + len(data)) + b"WAVE" + fmt + data


CLIP = wav()


def declaration(clip: bytes = CLIP, **over: object) -> dict[str, object]:
    return {"format": "wav", "bytes": len(clip), "duration_ms": 4200,
            "sha256": hashlib.sha256(clip).hexdigest(), "lead_ms": 1500,
            "tail_ms": 1500, **over}


def command(command_id: str = "vc-audio1", **extra: object) -> VoiceCommand:
    return VoiceCommand(command_id=command_id, instruction=INSTRUCTION,
                        spoken_at=datetime.now(UTC), **extra)


@pytest.fixture(autouse=True)
def _listener_token(monkeypatch):
    monkeypatch.setattr(get_settings(), "voice_listener_token", TOKEN)


async def put(command_id: str, body: bytes, token: str | None = TOKEN,
              headers: dict[str, str] | None = None) -> httpx.Response:
    sent = {"Content-Type": "audio/wav", **(headers or {})}
    if token is not None:
        sent["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()),
                                 base_url="http://gw") as client:
        return await client.put(f"/v1/voice/command/{command_id}/audio",
                                content=body, headers=sent)


async def clips() -> list[VoiceCommandAudioRow]:
    async with get_session() as s:
        return list((await s.execute(select(VoiceCommandAudioRow))).scalars())


class TestDeclaration:
    @pytest.mark.parametrize("bad", [
        {"format": "mp3"}, {"bytes": 0}, {"bytes": AUDIO_MAX_BYTES + 1},
        {"duration_ms": 0}, {"sha256": "abc"}, {"sha256": "z" * 64},
        {"lead_ms": -1}, {"tail_ms": -5},
    ], ids=["format", "empty", "too-big", "duration", "short-sha", "non-hex", "lead", "tail"])
    def test_bad_declaration_is_rejected(self, bad):
        with pytest.raises(ValidationError):
            command(audio=declaration(**bad))

    def test_old_listener_without_audio_still_works(self):
        assert command().audio is None

    @pytest.mark.asyncio
    async def test_declaration_is_kept_with_the_command(self, sqlite_db):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        row = await queue_row("vc-audio1")
        assert row.source["audio"]["sha256"] == hashlib.sha256(CLIP).hexdigest()
        assert row.source["audio"]["bytes"] == len(CLIP)


class TestUpload:
    @pytest.mark.asyncio
    async def test_concurrent_command_and_clip_retries(self, sqlite_db, monkeypatch):
        # Both requests have checked the queue before either inserts its event.
        flush = AsyncSession.flush
        ready = asyncio.Barrier(2)

        async def meet_before_insert(session, *args, **kwargs):
            if any(isinstance(row, EventRow) for row in session.new):
                await asyncio.wait_for(ready.wait(), timeout=5)
            return await flush(session, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "flush", meet_before_insert)
        body = command(audio=declaration())
        replies = await asyncio.gather(*(accept_voice_command(body, x_internal_secret=SECRET)
                                         for _ in range(2)))
        assert replies[0].event_id is not None and replies[0].event_id == replies[1].event_id
        assert sorted(r.deduped for r in replies) == [False, True]
        uploads = await asyncio.gather(*(put(body.command_id, CLIP) for _ in range(2)))
        assert all(reply.status_code == 200 for reply in uploads)
        assert sorted(reply.json()["deduped"] for reply in uploads) == [False, True]
        assert len(await clips()) == 1 and await clip_content(body.command_id) == CLIP

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid", [b"RIFF\x04\x00\x00\x00WAVE", CLIP[:-2], wav(b"")])
    async def test_unplayable_wav_is_not_stored_even_with_matching_hash(self, sqlite_db, invalid):
        await accept_voice_command(command(audio=declaration(invalid)), x_internal_secret=SECRET)
        assert (await put("vc-audio1", invalid)).status_code == 422
        assert not await clips()

    @pytest.mark.asyncio
    async def test_clip_is_stored_and_repeat_is_idempotent(self, sqlite_db):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        first = await put("vc-audio1", CLIP)
        again = await put("vc-audio1", CLIP)
        assert first.status_code == 200 and first.json()["deduped"] is False
        assert again.status_code == 200 and again.json()["deduped"] is True
        [clip] = await clips()
        assert clip.content == CLIP and clip.duration_ms == 4200
        assert clip.sha256 == hashlib.sha256(CLIP).hexdigest()
        view = await load_command_view("vc-audio1")
        assert view.event is not None and INSTRUCTION in view.event.content_text
        assert view.clip is not None and view.clip.size_bytes == len(CLIP)
        assert await clip_content("vc-audio1") == CLIP

    @pytest.mark.asyncio
    async def test_unknown_command_is_404(self, sqlite_db):
        assert (await put("vc-nope", CLIP)).status_code == 404
        assert await clips() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("token", [None, "wrong", ""], ids=["missing", "wrong", "empty"])
    async def test_without_listener_token_is_401(self, sqlite_db, token):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        assert (await put("vc-audio1", CLIP, token=token)).status_code == 401
        assert await clips() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth", [f"Basic {TOKEN}", TOKEN, f"Bearer {TOKEN}x"])
    async def test_not_a_bearer_of_the_token_is_401(self, sqlite_db, auth):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        r = await put("vc-audio1", CLIP, token=None, headers={"Authorization": auth})
        assert r.status_code == 401 and await clips() == []

    @pytest.mark.asyncio
    async def test_internal_secret_is_no_longer_accepted(self, sqlite_db):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        r = await put("vc-audio1", CLIP, token=None, headers={"X-Internal-Secret": SECRET})
        assert r.status_code == 401 and await clips() == []

    @pytest.mark.asyncio
    async def test_token_unset_on_server_is_503_even_with_a_token(self, sqlite_db,
                                                                  monkeypatch):
        monkeypatch.setattr(get_settings(), "voice_listener_token", "")
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        for token in (TOKEN, "", None):
            r = await put("vc-audio1", CLIP, token=token)
            assert r.status_code == 503
            assert r.json() == {"detail": "voice clip upload disabled"}
        assert await clips() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["owner", "retention"])
    async def test_deleted_clip_is_410_and_never_stored_again(self, sqlite_db, reason):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        assert (await put("vc-audio1", CLIP)).status_code == 200
        assert await tombstone_clip("vc-audio1", reason) is True
        for _ in range(2):
            assert (await put("vc-audio1", CLIP)).status_code == 410
        [clip] = await clips()
        assert clip.content is None and clip.deleted_reason == reason
        assert await clip_content("vc-audio1") is None

    @pytest.mark.asyncio
    async def test_not_a_wav_is_422(self, sqlite_db):
        junk = b"ID3" + b"\x00" * 100
        await accept_voice_command(command(audio=declaration(junk)), x_internal_secret=SECRET)
        assert (await put("vc-audio1", junk)).status_code == 422

    @pytest.mark.asyncio
    async def test_sha_mismatch_is_409(self, sqlite_db):
        other = wav(b"\x07\x00" * 800)
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        assert (await put("vc-audio1", other)).status_code == 409
        assert await clips() == []

    @pytest.mark.asyncio
    async def test_size_mismatch_is_409(self, sqlite_db):
        await accept_voice_command(command(audio=declaration(bytes=len(CLIP) + 2)),
                                   x_internal_secret=SECRET)
        assert (await put("vc-audio1", CLIP)).status_code == 409

    @pytest.mark.asyncio
    async def test_command_without_declaration_is_409(self, sqlite_db):
        await accept_voice_command(command(), x_internal_secret=SECRET)
        assert (await put("vc-audio1", CLIP)).status_code == 409

    @pytest.mark.asyncio
    async def test_over_16_mib_is_413_before_reading(self, sqlite_db):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        huge = {"Content-Length": str(AUDIO_MAX_BYTES + 1)}
        assert (await put("vc-audio1", CLIP, headers=huge)).status_code == 413

    @pytest.mark.asyncio
    async def test_body_over_16_mib_is_413(self, sqlite_db):
        await accept_voice_command(command(audio=declaration()), x_internal_secret=SECRET)
        big = CLIP + b"\x00" * AUDIO_MAX_BYTES
        assert (await put("vc-audio1", big)).status_code == 413
        assert await clips() == []

    @pytest.mark.asyncio
    async def test_lying_content_length_is_still_capped(self):
        async def chunks():
            for _ in range(5):
                yield b"\x00" * 1000

        with pytest.raises(ClipRejected) as exc:
            await read_capped(chunks(), 3000)
        assert exc.value.status == 413

    @pytest.mark.asyncio
    async def test_audio_limit_does_not_widen_other_routes(self, sqlite_db):
        body = b"{" + b" " * (3 * 1024 * 1024) + b"}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()),
                                     base_url="http://gw") as client:
            r = await client.post("/v1/voice/command", content=body,
                                  headers={"X-Internal-Secret": SECRET,
                                           "Content-Type": "application/json"})
        assert r.status_code == 413


class TestTaskRef:
    @pytest.fixture(autouse=True)
    def _room(self, monkeypatch):
        monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
        monkeypatch.delenv("DASHBOARD_BASE_URL", raising=False)

    @pytest.mark.asyncio
    async def test_declared_clip_becomes_url_ref(self, sqlite_db):
        await open_help_task(command_id="vc-audio1", event_id=7, instruction=INSTRUCTION,
                             source={"session_id": "s", "audio": declaration()})
        [task] = await tasks_in(ROOM)
        [ref] = [r for r in task.refs if r["kind"] == "url"]
        assert ref["ref"] == "https://dima.veranda.my/voice/commands/vc-audio1"
        assert ref["excerpt"].startswith("Аудио просьбы (4 с) — прослушать в пульте; распознано: ")
        assert INSTRUCTION in ref["excerpt"]
        assert {r["kind"] for r in task.refs} >= {"voice_event", "voice_command", "source"}

    @pytest.mark.asyncio
    async def test_long_instruction_is_cut_to_excerpt_limit(self, sqlite_db):
        long_text = "проверь " * 100
        await open_help_task(command_id="vc-audio2", event_id=None, instruction=long_text,
                             source={"audio": declaration()})
        [task] = await tasks_in(ROOM)
        [ref] = [r for r in task.refs if r["kind"] == "url"]
        assert len(ref["excerpt"]) <= 300 and ref["excerpt"].endswith("…")
        validate_refs(task.refs)

    @pytest.mark.asyncio
    async def test_no_declaration_no_url_ref(self, sqlite_db):
        await open_help_task(command_id="vc-audio3", event_id=7, instruction=INSTRUCTION,
                             source={"session_id": "s"})
        [task] = await tasks_in(ROOM)
        assert all(r["kind"] != "url" for r in task.refs)
