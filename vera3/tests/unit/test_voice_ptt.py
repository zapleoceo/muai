"""A long push-to-talk recording crosses the gateway, queue and Room unchanged."""
from __future__ import annotations

import hashlib
import io
import wave
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from bot_telegram import voice_step, voice_texts
from gateway.app import create_app
from gateway.config import get_settings
from gateway.voice_command import VoiceCommand
from pydantic import ValidationError
from vera_shared.voice_command_audio import load_command_view
from vera_shared.voice_help import completeness
from vera_shared.voice_help.hold import awaits_owner
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    messages_in,
    queue_row,
    tasks_in,
)

COMMAND = "ptt-sample"
AUDIO = {"format": "wav", "bytes": 6_400_044, "duration_ms": 200_000, "sha256": "0" * 64}


@pytest.mark.parametrize("field", ["instruction", "fragment"])
@pytest.mark.parametrize(("fields", "limit"), [
    ({"command_id": COMMAND, "audio": AUDIO}, 12_000),
    ({"command_id": COMMAND}, 2_000),
    ({"command_id": "vc-normal", "audio": AUDIO}, 2_000),
    ({"command_id": "vc-normal"}, 2_000),
    ({"command_id": COMMAND, "audio": AUDIO, "kind": "reprompt"}, 2_000),
])
def test_text_limits(field, fields, limit):
    def validate(size: int) -> VoiceCommand:
        text = "я" * size
        return VoiceCommand.model_validate({
            **fields, "spoken_at": datetime.now(UTC),
            "instruction": text if field == "instruction" else "проверь",
            "fragment": [{"start": 0, "end": 1, "text": "начало"},
                         {"start": 1, "end": 200, "text": text if field == "fragment" else "конец"}],
        })

    validate(limit)
    with pytest.raises(ValidationError):
        validate(limit + 1)


def _clip() -> bytes:
    data = io.BytesIO()
    with wave.open(data, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        audio.writeframes(bytes(200 * 16000 * 2))
    return data.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_ptt_keeps_entire_request_and_respects_source_hold(sqlite_db, monkeypatch, uncertain):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    monkeypatch.setattr(get_settings(), "voice_listener_token", "test-ptt")
    clip = _clip()
    text = "Проверь отчёт. ".ljust(11_980, "я") + " Не публикуй ничего."
    assert len(text) == 12_000
    body = {
        "command_id": COMMAND, "session_id": COMMAND, "spoken_at": datetime.now(UTC).isoformat(),
        "instruction": text, "fragment": [{"start": 0, "end": 200, "text": text}],
        "audio": {**AUDIO, "sha256": hashlib.sha256(clip).hexdigest()},
        "confidence": 0.95, "guard": "own", "guard_version": 2,
        "doubts": ["unclosed"] if uncertain else [],
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://gw") as client:
        result = await client.post("/v1/voice/command", json=body, headers={"X-Internal-Secret": SECRET})
        assert result.status_code == 200
        upload = await client.put(f"/v1/voice/command/{COMMAND}/audio", content=clip,
                                  headers={"Authorization": "Bearer test-ptt", "Content-Type": "audio/wav"})
        assert upload.status_code == 200
    view = await load_command_view(COMMAND)
    assert view.clip.duration_ms == 200_000
    assert view.event.content_text.endswith(text)
    assert view.event.metadata_["fragment"][0]["text"] == text
    assert view.event.metadata_["author_role"] == ("unverified" if uncertain else "self")
    assert view.command.instruction == text
    assert len(voice_texts.stale_text(view.command, timedelta(hours=1))) < 4096
    assert len(voice_texts.ack_text(text)) < 4096
    sender = Recorder()
    if uncertain:
        judge = AsyncMock(return_value=completeness.Verdict(completeness.TASK))
        monkeypatch.setattr(completeness, "judge", judge)
        assert await voice_step.process_one(sender, OWNER)
        judge.assert_awaited_once_with(text, view.event.id)
        assert (await queue_row(COMMAND)).instruction == text
    assert await voice_step.process_one(sender, OWNER)
    [task] = await tasks_in(ROOM)
    assert task.auto_pickup is not uncertain
    assert await awaits_owner(ROOM, task.task_id) is uncertain
    assert len(task.next_action) <= 2000 and "Read the complete original request" in task.next_action
    opening = next(m for m in await messages_in(ROOM) if m.message_id == task.task_id)
    assert text in opening.body
