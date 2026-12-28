"""Synthetic Hub entry -> MCP -> userbot -> second checker -> Telegram double."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, update
from telethon import types
from test_telegram_duet_userbot import CHAT
from test_telegram_hub import HUB_TOKEN, REQ, apps, payload
from test_telegram_hub_check import OTHER, both, owner_card, refused
from test_telegram_upload import CAPTION, DATA, NAME, PHOTO, chunk, parts
from vera_hub.app import MCP_PATH, build_app
from vera_hub.auth import AgentAuth
from vera_hub.calls import drain_calls
from vera_hub.upstreams import Registry
from vera_shared.db import duet_media as media
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.hub.secrets import seal

pytestmark = pytest.mark.asyncio
PREFIX = "personal__telegram__telegram_"


@asynccontextmanager
async def proxy(app):
    async with get_session() as db:
        await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "telegram")
                         .values(secret_enc=seal(HUB_TOKEN)))
        rows = list(await db.scalars(select(HubUpstreamRow)))
        agents = {a.name: a for a in await db.scalars(select(HubAgentRow))}

    async def load():
        return rows

    async def lookup(token):
        return agents.get(token)

    upstream = httpx.AsyncClient(transport=app.public._transport, base_url="http://mcp:8000")
    registry = Registry(loader=load, http=upstream)
    server = build_app(registry, AgentAuth(lookup, AsyncMock()), background=False)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            async def invoke(name, actor="dot", **args):
                body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": PREFIX + name, "arguments": args}}
                response = await client.post(MCP_PATH, json=body, headers={"Authorization": "Bearer " + actor})
                assert response.status_code == 200
                return response
            yield invoke
    finally:
        await drain_calls()
        await registry.close()


@pytest.mark.parametrize("mode", ["document", "photo"])
async def test_verified_file_over_hub(monkeypatch, sqlite_db, caplog, mode):
    caplog.set_level(logging.DEBUG)
    # The SQLite test driver traces every SQL parameter at DEBUG, including
    # the approval digest stored by design. Exercise the app and audit logs.
    caplog.set_level(logging.INFO, logger="aiosqlite")
    monkeypatch.setenv("HUB_SECRET_KEY", "k" * 64)
    audit = AsyncMock()
    monkeypatch.setattr("vera_hub.calls.insert_call", audit)
    photo = mode == "photo"
    data = PHOTO if photo else bytes(range(256)) * 4096 + DATA
    name = "synthetic-private.png" if photo else NAME
    digest = hashlib.sha256(data).hexdigest()
    count = (len(data) + media.CHUNK - 1) // media.CHUNK
    async with apps(monkeypatch) as app:
        await both(app)
        app.telegram.send_file = AsyncMock(return_value=SimpleNamespace(id=42))

        async def upload(path, file_name, file_size):
            assert file_name == name and file_size == len(data)
            assert Path(path).read_bytes() == data
            return "synthetic"

        app.telegram.upload_file = AsyncMock(side_effect=upload)
        async with proxy(app) as call:
            oversize = chunk(data, filename=name, mode=mode, content_base64="A" * (524288 + 4))
            assert "invalid_arguments" in refused(await call("upload_part", **oversize))
            for index in range(count):
                args = chunk(data, index, filename=name, mode=mode)
                uploaded = payload(await call("upload_part", **args))
                assert uploaded["part"] == index
                assert payload(await call("upload_part", **args)) == uploaded
            ident = uploaded["attachment_id"]
            request = {"attachment_id": ident, "request_id": REQ, "text": CAPTION,
                       "chat_id": CHAT, "task_id": await owner_card()}
            pending = payload(await call("send_prepare", **request))
            assert pending["status"] == "checking"
            key = pending["pending_id"]
            assert "author_cannot_check" in refused(await call("send_check", pending_id=key))
            preview = payload(await call("send_check", OTHER, pending_id=key))
            assert preview["attachment"]["sha256"] == digest
            assert "hash_mismatch" in refused(await call("send_check", OTHER, pending_id=key, part=0, hash="0" * 64))
            review = {"pending_id": key, "hash": preview["hash"]}
            received = bytearray()
            for index in range(count):
                response = await call("send_check", OTHER, part=index, **review)
                received.extend(base64.b64decode(response.json()["result"]["content"][1]["resource"]["blob"]))
            assert received == data
            app.telegram.send_file.assert_not_awaited()
            done = payload(await call("send_check", OTHER, verdict="ok", **review))
            assert done["status"] == "sent" and not await parts()
            assert "not_waiting_for_check" in refused(await call("send_check", OTHER, verdict="ok", **review))
            app.telegram.send_file.assert_awaited_once()
            peer, file = app.telegram.send_file.await_args.args
            assert peer == CHAT and isinstance(file, types.InputMediaUploadedPhoto if photo
                                               else types.InputMediaUploadedDocument)
            assert app.telegram.send_file.await_args.kwargs["caption"] == CAPTION
        async with get_session() as db:
            logged = list(await db.scalars(select(McpAuditRow.args)))
    records = str(audit.await_args_list) + json.dumps(logged, ensure_ascii=False)
    fields = {"sha256": digest, "name": name, "caption": CAPTION, "hash": preview["hash"],
              "attachment_id": ident, "content": chunk(data)["content_base64"][:64]}
    leaks = {(key, r.name) for key, value in fields.items() for r in caplog.records if value in r.getMessage()}
    assert not leaks
    assert not [k for k, v in fields.items() if v in records]
