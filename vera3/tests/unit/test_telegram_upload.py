"""Only synthetic attachments through the in-process Hub endpoint, bot and userbot doubles."""
from __future__ import annotations

import base64
import hashlib
import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import duet_approval, own_messages
from ingestor_telegram import duet_dialogs
from sqlalchemy import select, update
from telegram_duet_support import SECRET as INTERNAL
from telethon import types
from test_telegram_duet_approval import OWNER, BotDouble
from test_telegram_duet_userbot import CHAT
from test_telegram_hub import APPROVAL, REQ, apps, call, payload
from test_telegram_hub_check import OTHER, both, check, owner_card, refused
from vera_shared.db import duet_media as media
from vera_shared.db import duet_pending as pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetUploadPart as Part
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
DATA = b"\x00\xffsynthetic-private-content\x00"
NAME = "Пример.bundle"
CAPTION = "Синтетический файл <без разметки>"
PHOTO = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


def chunk(data=DATA, part=0, **kwargs):
    return {"chat_id": CHAT, "filename": NAME, "sha256": hashlib.sha256(data).hexdigest(),
            "part": part, "parts": (len(data) + media.CHUNK - 1) // media.CHUNK,
            "content_base64": base64.b64encode(data[part * media.CHUNK:(part + 1) * media.CHUNK]).decode(), **kwargs}


async def upload(a, **kw):
    return payload(await call(a, "telegram_upload_part", **chunk(**kw)))["attachment_id"]


async def prepare(a, attachment_id, **kw):
    return await call(a, "telegram_send_prepare", attachment_id=attachment_id,
                      **{"chat_id": CHAT, "text": CAPTION, "request_id": REQ, **kw})


async def parts():
    async with get_session() as db:
        return list(await db.scalars(select(Part)))


class Files(BotDouble):
    def __init__(self):
        super().__init__()
        self.files = []

    async def send_document(self, owner, file, **kwargs):
        self.files.append(("document", owner, file.filename, Path(file.path).read_bytes(), kwargs))
        return SimpleNamespace(message_id=71)

    async def send_photo(self, owner, file, **kwargs):
        self.files.append(("photo", owner, file.filename, Path(file.path).read_bytes(), kwargs))
        return SimpleNamespace(message_id=72)


@pytest.mark.parametrize("mode,data", [("document", DATA), ("photo", PHOTO)])
async def test_owner_receives_file_once_and_no_body_is_logged(sqlite_db, monkeypatch, caplog, mode, data):
    caplog.set_level(logging.DEBUG)
    async with apps(monkeypatch) as a:
        await both(a)
        ident = await upload(a, chat_id=OWNER, data=data, mode=mode)
        assert (await upload(a, chat_id=OWNER, data=data, mode=mode)) == ident
        [staged] = await parts()
        assert NAME not in staged.sealed and base64.b64encode(data).decode() not in staged.sealed
        ready = payload(await prepare(a, ident, chat_id=OWNER))
        assert ready["status"] == "queued"
        assert payload(await prepare(a, ident, chat_id=OWNER)) == ready
        assert "request_id_reused" in refused(await prepare(a, ident, chat_id=OWNER, text="another"))
        bot = Files()
        await own_messages.deliver_queued(bot, OWNER)
        await own_messages.deliver_queued(bot, OWNER)
        [(kind, peer, name, content, options)] = bot.files
        assert (kind, peer, name, content) == (mode, OWNER, NAME, data)
        assert options["caption"] == CAPTION and options["parse_mode"] is None
        assert not a.telegram.sends and not await parts()
        assert payload(await prepare(a, ident, chat_id=OWNER))["status"] == "sent"
        async with get_session() as db:
            audit = list(await db.scalars(select(McpAuditRow).where(McpAuditRow.tool == "upload_part")))
            assert audit and all(row.args == {"hub": "dot"} for row in audit)
    for secret in (CAPTION, NAME, base64.b64encode(data).decode(), APPROVAL, INTERNAL, ident):
        assert secret not in caplog.text


async def test_binding_preview_and_owner_button(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        ident = await upload(a)
        for kw in ({"agent": OTHER}, {"chat_id": 11}):
            assert "attachment_incomplete" in refused(await prepare(a, ident, **kw))
        ready = payload(await prepare(a, ident, reply_to=42))
        assert ready["status"] == "pending"
        key = ready["pending_id"]
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert "DOT просит" in duet_approval.preview_html(await pending.get(key))
        assert bot.files[0][3] == DATA and bot.sent[0][2]["reply_to_message_id"] == 71
        assert not a.telegram.sends and await pending.decide(key, 71, True) == "stale"
        assert await pending.decide(key, bot.next_id, True) == "approved"
        a.telegram.upload_file = AsyncMock(return_value="file")
        a.telegram.send_file = AsyncMock(return_value=SimpleNamespace(id=42))
        response = await a.private.post("/duet/execute", json={"pending_id": key},
                                        headers={"X-Duet-Approval": APPROVAL})
        assert response.status_code == 200 and response.json()["status"] == "sent"
        args, kw = a.telegram.send_file.await_args
        assert args[0] == CHAT and isinstance(args[1], types.InputMediaUploadedDocument)
        assert args[1].attributes[0].file_name == NAME and args[1].force_file
        assert kw == {"caption": CAPTION, "reply_to": 42, "parse_mode": None}
        assert not await parts()


async def test_checked_parts_and_exact_review(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        data = b"x" * media.CHUNK + DATA
        assert "part_out_of_order" in refused(await call(a, "telegram_upload_part", **chunk(data, 1)))
        ident = await upload(a, data=data)
        assert "attachment_incomplete" in refused(await prepare(a, ident))
        assert await upload(a, data=data, part=1) == ident
        ready = payload(await prepare(a, ident, task_id=await owner_card()))
        assert ready["status"] == "checking"
        key = ready["pending_id"]
        shown = payload(await check(a, key))
        assert shown["attachment"]["sha256"] == hashlib.sha256(data).hexdigest()
        assert "author_cannot_check" in refused(await check(a, key, agent="dot", part=0, hash=shown["hash"]))
        assert "hash_mismatch" in refused(await check(a, key, part=0))
        joined = b""
        for i in range(2):
            result = (await check(a, key, part=i, hash=shown["hash"])).json()["result"]
            joined += base64.b64decode(result["content"][1]["resource"]["blob"])
            assert "content_base64" not in result["structuredContent"]
        assert joined == data
        a.telegram.upload_file = AsyncMock(return_value="file")
        a.telegram.send_file = AsyncMock(side_effect=TimeoutError)
        assert "check_history" in refused(await check(a, key, verdict="ok", hash=shown["hash"]))
        assert payload(await call(a, "telegram_send_status", pending_id=key))["status"] == "unknown"
        assert "not_waiting_for_check" in refused(await check(a, key, verdict="ok", hash=shown["hash"]))
        a.telegram.send_file.assert_awaited_once()
        assert not await parts()


async def test_upload_rejects_invalid_or_expired_input(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        for change in ({"parts": 0}, {"content_base64": ""}, {"content_base64": "%%%"},
                       {"filename": "../file"}, {"filename": "a\nb"}, {"part": 1}, {"parts": 135}):
            refused(await call(a, "telegram_upload_part", **{**chunk(), **change}))
        assert not await parts()
        oversized = chunk(b"x" * media.CHUNK, parts=28, mode="photo")
        assert "invalid_part_or_size" in refused(await call(a, "telegram_upload_part", **oversized))
        assert not await parts()
        monkeypatch.setenv("TELEGRAM_UPLOAD_STORAGE_MIB", "0")
        assert "upload_storage_full" in refused(await call(a, "telegram_upload_part", **chunk()))
        monkeypatch.delenv("TELEGRAM_UPLOAD_STORAGE_MIB")
        ident = await upload(a, sha256="a" * 64)
        assert "attachment_hash_mismatch" in refused(await prepare(a, ident))
        assert "part_conflict" in refused(await call(a, "telegram_upload_part", **chunk(b"wrong", sha256="a" * 64)))
        async with get_session() as db:
            await db.execute(update(Part).values(expires_at=utc_naive_now() - timedelta(seconds=1)))
        await pending.expire_overdue()
        assert not await parts()


@pytest.mark.parametrize("tamper", [True, False])
async def test_tampering_or_revocation_prevents_delivery(sqlite_db, monkeypatch, tamper):
    async with apps(monkeypatch) as a:
        await both(a)
        ident = await upload(a, chat_id=OWNER)
        ready = payload(await prepare(a, ident, chat_id=OWNER, text=""))
        async with get_session() as db:
            if tamper:
                await db.execute(update(Part).values(sealed="broken"))
            else:
                await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(enabled=False))
        bot = Files()
        await own_messages.deliver_queued(bot, OWNER)
        answer = await pending.get(ready["pending_id"])
        assert answer.status in ("rejected", "revoked")
        assert not bot.files and not bot.sent and not await parts()


async def test_only_hub_can_stage_attachment_and_cancel_removes_all_parts(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        response = await a.private.post("/duet/upload_part", json=chunk(), headers={"Authorization": "Bearer test"})
        assert response.status_code in (403, 422)
        assert not await parts()
        data = DATA + b"z" * media.CHUNK
        ident = await upload(a, data=data)
        await upload(a, data=data, part=1)
        refused(await prepare(a, ident, text="😀" * 513))
        key = payload(await prepare(a, ident, text=""))["pending_id"]
        assert len(await parts()) == 2
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert await pending.decide(key, bot.next_id, False) == "cancelled"
        assert await pending.decide(key, bot.next_id, True) == "stale"
        assert not await parts() and not a.telegram.sends


async def test_owner_card_cancelled_during_upload_stops_checked_send(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        task = await owner_card()
        key = payload(await prepare(a, await upload(a), task_id=task))["pending_id"]
        shown = payload(await check(a, key))

        async def cancel(*args, **kwargs):
            async with get_session() as db:
                await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == task).values(status="cancelled"))
            return "uploaded"

        a.telegram.upload_file = AsyncMock(side_effect=cancel)
        a.telegram.send_file = AsyncMock(return_value=SimpleNamespace(id=42))
        refused(await check(a, key, verdict="ok", hash=shown["hash"]))
        a.telegram.upload_file.assert_awaited_once()
        a.telegram.send_file.assert_not_awaited()
        assert (await pending.get(key)).status == "failed"
        assert not await parts()


async def test_grant_revoked_during_upload_stops_final_send(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        key = payload(await prepare(a, await upload(a, mode="photo", data=PHOTO)))["pending_id"]
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert await pending.decide(key, bot.next_id, True) == "approved"

        async def revoke(*args, **kwargs):
            async with get_session() as db:
                await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(enabled=False))
            return "uploaded"

        a.telegram.upload_file = revoke
        a.telegram.send_file = AsyncMock()
        result = await a.private.post("/duet/execute", json={"pending_id": key},
                                      headers={"X-Duet-Approval": APPROVAL})
        assert result.status_code == 409 and (await pending.get(key)).status == "revoked"
        a.telegram.send_file.assert_not_awaited()
        assert not await parts()


async def test_preview_retries_buttons_without_uploading_original_again(sqlite_db, monkeypatch):
    async with apps(monkeypatch) as a:
        await both(a)
        key = payload(await prepare(a, await upload(a)))["pending_id"]
        bot = Files()
        send = bot.send_message
        bot.send_message = AsyncMock(side_effect=RuntimeError)
        monkeypatch.setattr(duet_approval, "classify_send_error", lambda _: "error")
        await duet_approval._show_previews(bot, OWNER)
        assert (await pending.get(key)).original_message_id == 71
        duet_approval._refused.pop(key)
        bot.send_message = send
        await duet_approval._show_previews(bot, OWNER)
        assert len(bot.files) == 1 and bot.sent[0][2]["reply_to_message_id"] == 71
        assert await pending.decide(key, bot.next_id, False) == "cancelled"


@pytest.mark.parametrize("timeout", [True, False])
async def test_upload_timeout_or_late_policy_block_clears_file(sqlite_db, monkeypatch, timeout):
    async with apps(monkeypatch) as a:
        await both(a)
        key = payload(await prepare(a, await upload(a)))["pending_id"]
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert await pending.decide(key, bot.next_id, True) == "approved"
        gate = AsyncMock(side_effect=[SimpleNamespace(allowed=True), SimpleNamespace(allowed=False)])
        monkeypatch.setattr(duet_dialogs, "check_action", gate)
        a.telegram.upload_file = AsyncMock(side_effect=TimeoutError if timeout else None, return_value="uploaded")
        a.telegram.send_file = AsyncMock()
        response = await a.private.post("/duet/execute", json={"pending_id": key},
                                        headers={"X-Duet-Approval": APPROVAL})
        assert response.status_code == (504 if timeout else 403)
        assert gate.await_count == (1 if timeout else 2)
        a.telegram.send_file.assert_not_awaited()
        assert not Path(a.telegram.upload_file.await_args.args[0]).exists()
        assert (await pending.get(key)).status == "failed" and not await parts()
