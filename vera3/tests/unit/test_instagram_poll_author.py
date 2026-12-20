"""Offline regressions for the actual Instagram polling and delivery path."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from ingestor_instagram import __main__ as ig


def fake_poll(monkeypatch, sender_id, username):
    user = SimpleNamespace(pk="21", username=username)
    thread = SimpleNamespace(id=1, users=[user], thread_title="conversation")
    message = SimpleNamespace(id=17, user_id=sender_id, text="test", timestamp=None, item_type="text")
    client = SimpleNamespace(user_id="11", direct_threads=Mock(return_value=[thread]),
                             direct_messages=Mock(return_value=[message]))
    monkeypatch.setattr(ig, "_existing_sids", AsyncMock(return_value=set()))
    monkeypatch.setattr(ig, "upsert_entity", AsyncMock())
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(("sender", "member", "direction", "role", "name"), [
    (21, "peer", "received", "counterparty", "peer"),
    (99, "peer", "received", "counterparty", None),
    (21, "", "received", "counterparty", None),
    (21, None, "received", "counterparty", None),
    (None, "peer", "unknown", "unknown", None),
    (11, "peer", "sent", "self", "owner"),
])
async def test_sender(monkeypatch, sender, member, direction, role, name):
    client = fake_poll(monkeypatch, sender, member)
    post = AsyncMock()
    monkeypatch.setattr(ig, "post_event", post)
    assert await ig.poll_once(client, "owner") == 1
    event = post.await_args.args[0]
    meta = event["metadata"]
    assert (meta["direction"], meta["author_role"], meta["sender_username"]) == (direction, role, name)
    assert meta["sender_id"] == sender
    if not name:
        assert "Неизвестный автор" in event["content_text"]
        assert "@owner" not in event["content_text"] and "@None" not in event["content_text"]
    if name == "peer":
        assert ig.upsert_entity.await_args.kwargs["identifier"] == "user:21"
        assert ig.upsert_entity.await_args.kwargs["name"] == "peer"
    else:
        ig.upsert_entity.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [201, 500])
async def test_graph_only_after_gateway_success(monkeypatch, code):
    client = fake_poll(monkeypatch, 21, "peer")
    transport = httpx.MockTransport(lambda req: httpx.Response(code, json={"ok": code == 201}))
    factory = httpx.AsyncClient
    monkeypatch.setattr(ig.httpx, "AsyncClient", lambda **kw: factory(transport=transport, **kw))
    expected = int(code == 201)
    assert await ig.poll_once(client, "owner") == expected
    assert ig.upsert_entity.await_count == expected
