"""Verify the native MCP file path with synthetic voice and a neighbouring file."""
from __future__ import annotations

import base64
import hashlib

import pytest
from gateway.config import get_settings
from gateway.voice_command import accept_voice_command
from test_voice_command_audio import CLIP, SECRET, TOKEN, command, declaration, put
from vera_mcp import room_tools
from vera_shared.db.engine import get_session
from vera_shared.db.models_office import OfficeImageRow, RoomTaskOriginRow
from vera_shared.db.models_voice import VoiceCommandAudioRow, VoiceCommandRow
from vera_shared.office.file_repository import RETENTION
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_clip_retention import purge_expired_clips
from vera_shared.voice_command_audio import clip_content, stored_clip, tombstone_clip
from vera_shared.voice_help.queue_state import mark_opened
from vera_shared.voice_help.room_intake import open_help_task
from voice_help_kit import ROOM, messages_in, queue_row, tasks_in

CID = "vc-attachment"
TEXT = b"synthetic neighbour"


@pytest.fixture(autouse=True)
def _room(sqlite_db, monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.setattr(get_settings(), "voice_listener_token", TOKEN)


async def _open(with_file: bool) -> tuple[str, int]:
    row = await queue_row(CID)
    tid = await open_help_task(command_id=CID, event_id=row.event_id,
                               instruction=row.instruction, source=row.source)
    await mark_opened(CID, tid, utc_naive_now())
    [task] = await tasks_in(ROOM)
    assert all(r["kind"] != "url" and not r.get("excerpt") for r in task.refs)
    [msg] = await messages_in(ROOM)
    assert "/voice/commands/" not in msg.body
    if with_file:
        digest = hashlib.sha256(TEXT).hexdigest()
        async with get_session() as s:
            s.add(RoomTaskOriginRow(room=ROOM, task_id=tid, creator_principal="vera",
                client_task_id=tid, payload_hash="0" * 64, origin={}, result_recipient={},
                attachments=[{"type": "document", "file_id": "plain", "mime": "text/plain",
                              "size": len(TEXT), "sha256": digest}]))
            await s.flush()
            s.add(OfficeImageRow(room=ROOM, task_id=tid, attachment_index=0,
                sha256=digest, content=TEXT, mime="text/plain", expires_at=utc_naive_now() + RETENTION))
    return tid, msg.id


@pytest.mark.asyncio
@pytest.mark.parametrize("with_file", [False, True])
@pytest.mark.parametrize("reason", ["owner", "retention"])
async def test_voice_is_a_revocable_office_file(monkeypatch, with_file, reason):
    await accept_voice_command(command(CID, audio=declaration(), confidence=0.95),
                               x_internal_secret=SECRET)
    if not with_file:
        assert (await put(CID, CLIP)).status_code == 200
    tid, mid = await _open(with_file)

    async def fetch(actor):
        monkeypatch.setattr(room_tools, "client_of", lambda ctx: actor)
        return await room_tools.room_message_get(mid, ROOM, tid, object())

    assert "attachments" not in await fetch("claude")
    lease = await tasks.claim(room=ROOM, task_id=tid, agent="claude", lease_seconds=300)
    if with_file:
        before = (await fetch("claude"))["attachments"]
        assert len(before) == 1 and before[0]["content"].encode() == TEXT
        assert (await put(CID, CLIP)).status_code == 200
    assert (await put(CID, CLIP)).json()["deduped"] is True
    assert "attachments" not in await fetch("codex")
    result = await fetch("claude")
    items = result.model_dump(by_alias=True)["structuredContent"]["attachments"]
    assert len(items) == 1 + int(with_file)
    if with_file:
        assert items[:-1] == before
    audio = items[-1]
    assert audio["index"] == int(with_file) and audio["mime"] == "audio/wav"
    assert audio["encoding"] == "mcp-resource" and audio["untrusted_data"]
    raw = base64.b64decode(result.content[-1].resource.blob, validate=True)
    assert raw == CLIP == await clip_content(CID)
    assert audio["sha256"] == hashlib.sha256(raw).hexdigest()
    await tasks.release(room=ROOM, task_id=tid, agent="claude",
                        fencing_token=lease["fencing_token"], status="open")
    assert "attachments" not in await fetch("claude")
    await tasks.claim(room=ROOM, task_id=tid, agent="codex", lease_seconds=300)
    assert "attachments" not in await fetch("claude")
    assert (await fetch("codex")).model_dump(by_alias=True)["structuredContent"]["attachments"] == items
    if reason == "owner":
        assert await tombstone_clip(CID, "owner")
    else:
        async with get_session() as s:
            clip = await s.get(VoiceCommandAudioRow, CID)
            clip.created_at = utc_naive_now() - RETENTION
        assert (await stored_clip(CID)).deleted
    assert await clip_content(CID) is None
    assert (await put(CID, CLIP)).status_code == 410
    for _ in range(2):
        assert (await fetch("codex")).get("attachments", []) == items[:-1]
        await purge_expired_clips()
    assert (await stored_clip(CID)).deleted_reason == reason
    assert "attachments" not in await fetch("claude")


@pytest.mark.asyncio
async def test_queue_binding_required(monkeypatch):
    await accept_voice_command(command(CID, audio=declaration(), confidence=0.95),
                               x_internal_secret=SECRET)
    tid, mid = await _open(False)
    assert (await put(CID, CLIP)).status_code == 200
    await tasks.claim(room=ROOM, task_id=tid, agent="claude", lease_seconds=300)
    monkeypatch.setattr(room_tools, "client_of", lambda ctx: "claude")
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, CID)
        row.task_id = "other"
    assert "attachments" not in await room_tools.room_message_get(mid, ROOM, tid, object())
