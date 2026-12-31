"""Social drafts, frozen Department actions and direct writes with synthetic providers."""
from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from dashboard.console.department import decision, factories
from editor_kit import LINK, ORDER, PLANNED, ready_cover, stored
from fastapi import HTTPException
from threads_kit import ThreadsServer
from vera_shared import instagram, outgoing_editor
from vera_shared.instagram import service as photos
from vera_shared.threads import repo, service
from vera_shared.threads.api import ThreadsAPI, ThreadsError
from vera_shared.threads.publish import publish


def draft(tool: str, args: dict) -> dict:
    reply = decision.Decision(actions=[decision.Action(tool=tool, args=args)])
    grants = {"tools": [tool], "documents": []}
    [action] = decision.validate_actions(reply, grants, {"actions": []})
    return action["args"]


@pytest.mark.asyncio
async def test_edition_edited_before_storage_then_replayed_verbatim(sqlite_db, monkeypatch: pytest.MonkeyPatch) -> None:
    original = {"target": "owner", "caption": 'Выпуск <a href="https://openai.com/index/launch">OpenAI</a> «<b>Цитата</b>»'}
    editor = Mock(wraps=outgoing_editor.prepare)
    monkeypatch.setattr(outgoing_editor, "prepare", editor)
    assert draft("editor.cover", ORDER) == ORDER
    args = draft("editor.text_photo", original)
    assert args == {"target": "owner", "caption": f"Выпуск {LINK} «<b>Цитата</b>»"}
    await ready_cover()
    for _ in range(2):
        await factories.execute("editor.text_photo", args, "post-ticket", scheduled_at=PLANNED)
    row = await stored()
    assert (row["caption"], row["request"]) == (args["caption"], "post-ticket")
    editor.assert_called_once_with(original["caption"], channel="telegram_bot", audience="public",
                                   purpose="post", markup="markdown")


def test_bad_draft_cannot_be_recorded() -> None:
    for tool, args in [
        ("editor.text_photo", {"target": "owner", "caption": "[Источник](javascript:bad)"}),
        ("threads.publish", {"text": LINK, "reply_to_id": "42"}),
    ]:
        with pytest.raises(HTTPException) as exc:
            draft(tool, args)
        assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("locked", [False, True])
async def test_direct_threads_post_and_reply_keep_target_and_image(locked: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    grant = {"access_token": "test-token", "expires_at": 9999999999}
    monkeypatch.setattr(repo, "snapshot", AsyncMock(return_value=(1, grant)))
    server = ThreadsServer()
    args = {"text": "<b>Версия</b>", "images": ["https://example.org/photo.jpg"], "reply_to_id": "24"}
    async with server.client() as http:
        await service.call("publish", args, ThreadsAPI(http), locked=locked)
    payload = server.calls[0][2]
    assert payload["text"] == (args["text"] if locked else "Версия")
    assert payload["reply_to_id"] == "24" and payload["image_url"] == args["images"][0]
    assert args["text"] == "<b>Версия</b>"


@pytest.mark.asyncio
async def test_threads_action_is_edited_once_before_dispatch(sqlite_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_SECRET_KEY", "test-key-" * 8)
    await service.ensure_connector()
    editor = Mock(return_value="Текст")
    monkeypatch.setattr(outgoing_editor, "prepare", editor)
    send = AsyncMock(return_value={"id": "999"})
    monkeypatch.setattr(service, "call", send)
    args = draft("threads.publish", {"text": "Черновик"})
    await factories.execute("threads.publish", args, "ticket")
    assert send.await_args.kwargs["locked"]
    assert send.await_args.args[1] == {"text": "Текст", "images": []}
    editor.assert_called_once_with("Черновик", channel="threads", audience="public", purpose="post")


@pytest.mark.asyncio
@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("text", [LINK, "https://example.org/source", "«www.example.org»", "  \t"])
async def test_invalid_text_blocks_before_transport(text: str, locked: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await photos.run("send_message", {"text": text, "thread_id": "5"}, locked=locked)
    assert "error" in result and text not in str(result)
    spawn.assert_not_awaited()
    server = ThreadsServer()
    args = {"text": text, "images": ["https://example.org/1.jpg", "https://example.org/2.jpg"]}
    async with server.client() as http:
        with pytest.raises(ThreadsError):
            await publish(ThreadsAPI(http), "test-token", args, locked=locked)
    assert not server.calls


@pytest.mark.parametrize("locked", [False, True])
def test_instagram_photo_without_a_caption(locked: bool) -> None:
    args = {"caption": "", "image_base64": "eA=="}
    assert photos._prepare("publish_photo", args, locked=locked) == args


def test_formatting_cannot_reveal_a_split_address() -> None:
    text = "https<b>:</b>//example.org"
    with pytest.raises(ValueError):
        photos._prepare("send_message", {"text": text}, locked=False)
    with pytest.raises(HTTPException):
        draft("threads.publish", {"text": text})


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "field", "other", "audience", "purpose"), [
    ("send_message", "text", {"thread_id": "12"}, "external", "reply"),
    ("reply_comment", "text", {"media_id": "12", "comment_id": "21"}, "public", "reply"),
    ("publish_photo", "caption", {"image_base64": "eA=="}, "public", "post"),
])
async def test_instagram_prepares_only_the_author_field(action: str, field: str, other: dict, audience: str,
                                                       purpose: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instagram, "store", SimpleNamespace(locked=nullcontext, load=dict), raising=False)
    pipe = AsyncMock(return_value=(b'{"result":{"id":"9"},"session":null}', None))
    process = SimpleNamespace(communicate=pipe, returncode=0)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    editor = Mock(return_value="Готово")
    monkeypatch.setattr(outgoing_editor, "prepare", editor)
    args = {**other, field: "Исходник"}
    for locked in (False, True):
        await photos.run(action, args, locked=locked)
        payload = json.loads(pipe.await_args.args[0])
        assert payload["args"] == {**other, field: "Исходник" if locked else "Готово"}
        assert payload["action"] == action and args[field] == "Исходник"
    editor.assert_called_once_with("Исходник", channel="instagram", audience=audience, purpose=purpose)
