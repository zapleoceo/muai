"""Instagram behavior through a substituted private API transport."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from vera_hub.instagram_mcp import InstagramConnector
from vera_shared.instagram import client, service, store


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setenv("HUB_SECRET_KEY", "instagram-test-key-" + "x" * 40)
    cl = Mock(user_id=None)
    cl.get_settings.return_value = {
        "authorization_data": {"ds_user_id": "42"},
        "cookies": {"sessionid": "private-session"},
    }
    cl.login.return_value = True
    monkeypatch.setattr(client, "build", Mock(return_value=cl))

    async def communicate(payload: bytes) -> tuple[bytes, None]:
        body = json.loads(payload)
        result, session = await asyncio.to_thread(
            service._run, body["action"], body["args"], body["session"]
        )
        return json.dumps({"result": result, "session": session}).encode(), None

    process = SimpleNamespace(communicate=communicate, returncode=0)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    return cl


async def connected() -> None:
    assert (
        await service.run(
            "login", {"username": "owner", "password": "private-password"}
        )
    )["state"] == "connected"


@pytest.mark.asyncio
async def test_login_persists_only_encrypted_session_and_restores_owner(provider):
    await connected()
    raw = (store.ROOT / "session").read_text()
    assert all(
        secret not in raw for secret in ["private-session", "private-password", "owner"]
    )
    assert "password" not in store.load()
    assert (store.ROOT / "session").stat().st_mode & 0o777 == 0o600
    provider.user_medias_v1.return_value = [
        SimpleNamespace(
            pk=3926123456789012345,
            code="post",
            caption_text="BEER AI",
            like_count=12,
            comment_count=3,
        )
    ]
    result = await service.run("posts")
    assert result["posts"][0]["pk"] == "3926123456789012345"
    assert result["posts"][0]["like_count"] == 12
    assert result["posts"][0]["comment_count"] == 3
    provider.user_medias_v1.assert_called_once_with(42, 3)
    assert client.build.call_args.args[0]["cookies"]["sessionid"] == "private-session"
    assert "settings" not in await service.run("status")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "args", "method", "expected"),
    [
        (
            "comments",
            {"media_id": "1"},
            "media_comments",
            {"comments": [{"pk": "3", "text": "hi"}]},
        ),
        (
            "reply_comment",
            {"media_id": "1", "comment_id": "3", "text": "reply"},
            "media_comment",
            {"pk": "3", "text": "hi"},
        ),
        (
            "dialogs",
            {},
            "direct_threads",
            {"dialogs": [{"id": "7", "thread_title": "Reader"}]},
        ),
        (
            "messages",
            {"thread_id": "7"},
            "direct_messages",
            {"messages": [{"id": "8", "user_id": "9", "text": "hi"}]},
        ),
        (
            "send_message",
            {"thread_id": "7", "text": "hello"},
            "direct_send",
            {"id": "8"},
        ),
    ],
)
async def test_editor_operations(provider, action, args, method, expected):
    await connected()
    item = SimpleNamespace(pk="3", text="hi", id="8", user_id="9")
    returns = {
        "media_comments": [item],
        "media_comment": item,
        "direct_threads": [SimpleNamespace(id="7", thread_title="Reader")],
        "direct_messages": [item],
        "direct_send": item,
    }
    getattr(provider, method).return_value = returns[method]
    result = await service.run(action, args)
    assert result == expected
    if action == "reply_comment":
        provider.media_comment.assert_called_once_with(
            "1", "reply", replied_to_comment_id=3
        )
    if action == "send_message":
        provider.direct_send.assert_called_once_with("hello", thread_ids=[7])


@pytest.mark.asyncio
async def test_publish_once_without_extra_confirmation_and_removes_image(provider):
    await connected()
    paths = []

    def upload(path, caption):
        assert path.read_bytes() == b"image"
        assert caption == "BEER AI"
        paths.append(path)
        return SimpleNamespace(pk="11", code="photo")

    provider.photo_upload.side_effect = upload
    assert await service.run(
        "publish_photo",
        {"image_base64": base64.b64encode(b"image").decode(), "caption": "BEER AI"},
    ) == {"pk": "11", "code": "photo"}
    assert provider.photo_upload.call_count == 1
    assert not paths[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "state"),
    [
        (client.OwnerChallenge, "challenge"),
        (type("ChallengeRequired", (Exception,), {}), "challenge"),
        (type("TwoFactorRequired", (Exception,), {}), "two_factor"),
        (type("LoginRequired", (Exception,), {}), "expired"),
    ],
)
async def test_challenge_stops_operations_without_leaking_secrets(
    provider, error, state
):
    await connected()
    provider.user_medias_v1.side_effect = error("private-password private-session")
    result = await service.run("posts")
    assert result["state"] == state
    assert "private-" not in json.dumps(result)
    await service.run("posts")
    assert provider.user_medias_v1.call_count == 1


@pytest.mark.asyncio
async def test_transient_error_does_not_invalidate_session_or_retry_writes(provider):
    await connected()
    provider.direct_send.side_effect = TimeoutError("private-session")
    result = await service.run("send_message", {"thread_id": "7", "text": "hello"})
    assert "private-session" not in json.dumps(result)
    assert provider.direct_send.call_count == 1
    assert (await service.run("status"))["linked"]
    await service.run("disconnect")
    assert store.load() == {"state": "new"}
    assert "error" in await service.run("posts")


@pytest.mark.asyncio
async def test_mcp_catalog_and_validation_do_not_offer_login(provider):
    connector = InstagramConnector()
    specs = connector.tool_specs()
    assert len(specs) == 8
    assert not any(s["name"] == "login" for s in specs)
    for name, args in [
        ("login", {}),
        ("posts", {"amount": True}),
        ("posts", {"amount": 0}),
        ("messages", {}),
        ("publish_photo", {"path": "/etc/passwd"}),
    ]:
        assert (await connector.call_tool(name, args, {}))["isError"]
    provider.login.assert_not_called()
    await connected()
    provider.user_medias_v1.return_value = []
    result = await connector.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "posts", "arguments": {"amount": 3}},
        }
    )
    assert result["result"]["structuredContent"] == {"posts": []}
