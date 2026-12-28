"""Exercise both Hub entry modes. No external network or Telegram session."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
from unittest.mock import AsyncMock

import pytest
from hub_lazy_support import Hub
from hub_support import FakeUpstream, row
from mcp.server.mcpserver.exceptions import ToolError
from test_telegram_hub import add_agent, apps, call
from vera_hub.app import MAX_REQUEST, MCP_PATH
from vera_hub.caller import AGENT_HEADER
from vera_mcp.tool_boundary import TelegramHubServer

pytestmark = pytest.mark.asyncio
PREFIX = "personal__telegram__"
UPLOAD = "telegram_upload_part"
PREPARE = "telegram_send_prepare"
CHECK = "telegram_send_check"


def synthetic_hub(monkeypatch):
    monkeypatch.setenv("HUB_INTERNAL_HOSTS", "mcp")
    hub = Hub(monkeypatch, cache="on")
    upstream = FakeUpstream([UPLOAD, PREPARE, CHECK])
    hub.fakes["mcp"] = upstream
    hub.rows.append(row(4, "personal", "telegram", "http://mcp:8000/mcp/telegram-hub",
                        cache_ttl_s=300))
    return hub, upstream


async def test_chunked_upload_through_catalog_no_payload_in_logs(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    source = AsyncMock()
    monkeypatch.setattr("vera_hub.calls.note_call", source)
    hub, upstream = synthetic_hub(monkeypatch)
    hub.agents["duet"].tools_mode = "catalog"
    data = bytes(range(256)) * 4097  # larger than one HTTP request
    size = 384 * 1024
    sha = hashlib.sha256(data).hexdigest()
    attachment = "c" * 64
    filename = "synthetic-private-document.bin"
    caption = "synthetic-private-caption"
    pieces = [data[i:i + size] for i in range(0, len(data), size)]
    async with hub.client:
        for index, chunk in enumerate(pieces):
            args = {"chat_id": 11, "filename": filename, "part": index, "parts": len(pieces),
                    "content_base64": base64.b64encode(chunk).decode(), "sha256": sha, "mode": "document"}
            reply = await hub.tool("duet", "hub_call", name=PREFIX + UPLOAD, arguments=args, purpose=filename)
            assert "result" in reply
        assert upstream.calls() == [UPLOAD] * len(pieces)
        calls = [r for r in upstream.requests if json.loads(r.content)["method"] == "tools/call"]
        assert all(r.headers[AGENT_HEADER] == "claude-duet" for r in calls)
        forwarded = [json.loads(r.content)["params"]["arguments"] for r in calls]
        assert b"".join(base64.b64decode(a["content_base64"]) for a in forwarded) == data
        assert [a["part"] for a in forwarded] == list(range(len(pieces)))
        prepare = {"chat_id": 11, "request_id": "synthetic-0001", "text": caption, "attachment_id": attachment}
        await hub.tool("duet", "hub_call", name=PREFIX + PREPARE, arguments=prepare, purpose=caption)
        hub.agents["duet"].allow = ["vera"]
        denied = await hub.tool("duet", "hub_call", name=PREFIX + UPLOAD, arguments=args)
        assert "error" in denied and upstream.calls() == [UPLOAD] * len(pieces) + [PREPARE]
    source.assert_not_awaited()
    audit = caplog.text + json.dumps(hub.calls)
    assert hub.calls and all(value not in audit for value in
                             (filename, caption, sha, attachment, forwarded[0]["content_base64"][:60]))


async def test_review_chunk_forwarded_without_verdict_and_oversize_rejected(monkeypatch):
    hub, upstream = synthetic_hub(monkeypatch)
    args = {"pending_id": 42, "hash": "f" * 64, "part": 0}
    async with hub.client:
        listed = (await hub.rpc("duet", "tools/list"))["result"]["tools"]
        assert PREFIX + UPLOAD in {tool["name"] for tool in listed}
        assert "result" in await hub.tool("duet", PREFIX + CHECK, **args)
        assert json.loads(upstream.requests[-1].content)["params"]["arguments"] == args
        too_large = await hub.client.post(MCP_PATH, headers={"Authorization": "Bearer duet"},
                                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                "params": {"name": PREFIX + UPLOAD, "arguments": {
                                                    "content_base64": "A" * MAX_REQUEST}}})
        assert too_large.status_code == 413 and upstream.calls() == [CHECK]


async def test_private_sdk_validation_and_decoder_failures_hide_file_fields(caplog):
    app = TelegramHubServer("synthetic")
    marker = "private-document-marker"

    @app.tool()
    async def upload(part: int, filename: str) -> str:
        raise ValueError(filename)

    with pytest.raises(ToolError, match="invalid_arguments") as bad:
        await app.call_tool("upload", {"part": marker, "filename": marker})
    with pytest.raises(ToolError, match="Check status") as failed:
        await app.call_tool("upload", {"part": 0, "filename": marker})
    assert marker not in str(bad.value) + str(failed.value) + caplog.text


async def test_telegram_realm_rejects_invalid_review_without_echo(monkeypatch, sqlite_db, caplog):
    caplog.set_level(logging.DEBUG)
    marker = "synthetic-invalid-file-digest"
    async with apps(monkeypatch) as app:
        await add_agent("dot")
        response = await call(app, CHECK, pending_id=42, hash=marker, note="A" * (384 * 1024))
        result = response.json()["result"]
        assert result["isError"] and "invalid_arguments" in result["content"][0]["text"]
        assert marker not in response.text + caplog.text
        assert not app.telegram.sends
