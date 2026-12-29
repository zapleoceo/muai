from __future__ import annotations

import asyncio
import io
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from dashboard.console.department.editor_media import prepare
from dashboard.console.department.public_news import ICT
from fastapi import HTTPException
from PIL import Image
from vera_shared.db import studio_state


@pytest.fixture
def editorial_store(monkeypatch: pytest.MonkeyPatch) -> dict:
    rows = {}
    lock = asyncio.Lock()

    async def find(kind: str, key: str) -> dict | None:
        return rows.get((kind, key))

    async def put(kind: str, key: str, value: dict) -> dict:
        rows[kind, key] = {**value, "id": key}
        return rows[kind, key]

    monkeypatch.setattr(studio_state, "atomic", lambda: lock)
    monkeypatch.setattr(studio_state, "find", find)
    monkeypatch.setattr(studio_state, "put", put)
    return rows


@pytest.mark.asyncio
async def test_prepare_retry_after_lost_reply() -> None:
    cover = io.BytesIO()
    Image.new("RGB", (1080, 1080)).save(cover, format="JPEG")
    keys = set()
    lose_reply = True

    async def hub(name: str, **args: object) -> dict:
        nonlocal lose_reply
        if name == "telegram_upload_part":
            assert args["chat_id"] == -123 and args["mode"] == "photo"
            return {"attachment_id": "a" * 64}
        if name == "telegram_send_prepare":
            assert args["text"] == "Weekly" and args["attachment_id"] == "a" * 64
            keys.add(args["request_id"])
            if lose_reply:
                lose_reply = False
                raise TimeoutError
            return {"pending_id": "pending"}
        assert name == "telegram_send_status"
        return {"status": "sent", "message_id": 321}

    args = {
        "target": "@aibeernhatrang",
        "owner_id": 123,
        "channel_id": -123,
        "scheduled_at": datetime(2026, 12, 26, 11, tzinfo=ICT),
        "cover": cover.getvalue(),
        "caption": "Weekly",
    }
    with pytest.raises(TimeoutError):
        await prepare(hub, **args)
    assert (await prepare(hub, **args))["message_id"] == 321
    assert keys == {"beer-ai:2026-12-26:-123"}


@pytest.mark.asyncio
async def test_deny_unapproved_chat_and_invalid_cover() -> None:
    hub = AsyncMock()
    args = {
        "owner_id": 123,
        "channel_id": -123,
        "scheduled_at": datetime.now(ICT),
        "cover": b"invalid",
        "caption": "Weekly",
    }
    for target, code in [("12345", 403), ("owner", 422)]:
        with pytest.raises(HTTPException) as error:
            await prepare(hub, target=target, **args)
        assert error.value.status_code == code
    hub.assert_not_awaited()


@pytest.mark.asyncio
async def test_weekly_cover_reused(editorial_store: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from dashboard.console.department import editor_cover

    broker = AsyncMock(return_value=('{"accent": "amber", "rings": 4}', {}))
    monkeypatch.setattr(editor_cover, "chat_async_via_broker", broker)
    result = await editor_cover.cover("first")
    assert result == await editor_cover.cover("second")
    assert result["width"] == result["height"] == 1080
    broker.assert_awaited_once()
    assert broker.call_args.kwargs["free_only"] and broker.call_args.kwargs["no_shell"]


@pytest.mark.asyncio
async def test_editor_chain(editorial_store: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from dashboard.console.department import editor_cover, editor_media, public_news

    now = public_news.edition_end(datetime.now(ICT))
    story = {"title": "Weekly AI", "objectID": "234", "created_at_i": int(now.timestamp()) - 1}
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"hits": [story]}))
    monkeypatch.setattr(public_news.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(editor_cover, "chat_async_via_broker",
                        AsyncMock(return_value=('{"accent":"lime","rings":3}', {})))
    item, = await public_news.search("AI")
    edition = (await editor_cover.cover("trigger"))["edition"]
    args = {"edition": edition, "target": "owner", "caption": item["title"]}
    draft = await editor_media.queue(**args, request_id="first")
    assert await editor_media.queue(**args, request_id="second") == draft
    with pytest.raises(HTTPException) as conflict:
        await editor_media.queue(**{**args, "caption": "different"}, request_id="changed")
    assert conflict.value.status_code == 409
    hub = AsyncMock(side_effect=[{"attachment_id": "d" * 64}, {"pending_id": "opaque"},
                                 {"status": "sent", "message_id": 88}])
    delivery = {"edition": edition, "target": "owner", "owner_id": 123, "channel_id": -123}
    receipt = await editor_media.deliver(hub, **delivery)
    assert receipt["message_id"] == 88
    assert receipt == await editor_media.deliver(hub, **delivery)
    assert hub.await_count == 3


@pytest.mark.asyncio
async def test_uncertain_prepare_is_never_replayed(editorial_store: dict) -> None:
    from dashboard.console.department import editor_media

    edition = editor_media.edition_end(datetime.now(ICT)).date().isoformat()
    await studio_state.put("editor_cover", edition, {"accent": "coral", "rings": 2})
    await editor_media.queue("owner", edition, "Local caption", "first")
    hub = AsyncMock(side_effect=[{"attachment_id": "a" * 64}, TimeoutError()])
    delivery = {"edition": edition, "target": "owner", "owner_id": 123, "channel_id": -123}
    with pytest.raises(TimeoutError):
        await editor_media.deliver(hub, **delivery)
    assert (await editor_media.deliver(hub, **delivery))["state"] == "unconfirmed"
    assert hub.await_count == 2
