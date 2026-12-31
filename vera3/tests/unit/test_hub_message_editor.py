"""Agent-facing guidance and exact delivery through the Hub, without external traffic."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from hub_github_support import REPO, FakeGithub, connector, ok
from threads_kit import ThreadsServer
from vera_hub.instagram_mcp import InstagramConnector
from vera_hub.rpc import INSTRUCTIONS
from vera_hub.threads_mcp import ThreadsConnector
from vera_mcp.room_instructions import ROOM_INSTRUCTIONS
from vera_shared import outgoing_editor
from vera_shared.instagram import service as photos
from vera_shared.threads import repo

PREPARE = "room_task_prepare_message"


def test_preparation_visible_in_connection_instructions() -> None:
    for instructions in (ROOM_INSTRUCTIONS, INSTRUCTIONS):
        assert PREPARE in instructions[:500] and "ready=false" in instructions[:500]
    assert all(field in ROOM_INSTRUCTIONS for field in ("subject", "plain", "html"))
    assert INSTRUCTIONS.count(outgoing_editor.STYLE) == 1


def test_github_only_guides_authors_on_human_facing_bodies() -> None:
    operations = {"issue_create", "issue_edit", "pr_create", "pr_edit", "issue_comment", "pr_comment", "pr_review"}
    specs = {spec["name"]: spec for spec in connector(FakeGithub()).tool_specs()}
    assert {name for name, spec in specs.items() if PREPARE in str(spec)} == operations
    for name in operations:
        prompt = specs[name]["inputSchema"]["properties"]["body"]["description"]
        purpose = "reply" if name.endswith(("_comment", "_review")) else "report"
        assert outgoing_editor.channel_instruction(channel="github", audience="team", purpose=purpose) in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["issue_comment", "pr_comment", "pr_review"])
async def test_github_delivers_the_exact_reviewed_body(name: str) -> None:
    review = name == "pr_review"
    path = "/pulls/3/reviews" if review else "/issues/3/comments"
    fake = FakeGithub({("POST", REPO + path): {"id": 5}})
    body = "Готово. [Проверка](https://example.org/run)\n```diff\n+if x < y:\n```\n<!-- checkpoint -->"
    fields = {"body": body, "event": "COMMENT"} if review else {"body": body}
    await ok(fake, name, {"repo": "muai", "number": 3, **fields})
    assert len(fake.requests) == 1
    assert json.loads(fake.requests[0].content) == fields


@pytest.mark.asyncio
async def test_only_social_text_writes_offer_locked_and_guidance() -> None:
    async with ThreadsServer().client() as http:
        specs = ThreadsConnector(http).tool_specs() + InstagramConnector().tool_specs()
    writes = {"publish", "reply_comment", "send_message", "publish_photo"}
    for spec in specs:
        schema = spec["inputSchema"]
        if spec["name"] not in writes:
            assert "locked" not in schema["properties"] and PREPARE not in str(spec)
            continue
        assert schema["properties"]["locked"]["type"] == "boolean" and "locked" not in schema["required"]
        assert PREPARE in spec["description"] and "поля для ссылок нет" in spec["description"]
        if spec["name"] == "publish":
            assert "purpose=reply" in spec["description"] and "purpose=post" in spec["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "fields"), [
    ("send_message", {"thread_id": "3", "text": "Точный <b>текст</b>"}),
    ("reply_comment", {"media_id": "4", "comment_id": "8", "text": "  Ответ  "}),
    ("publish_photo", {"image_base64": "eA==", "caption": "Точная подпись"}),
])
async def test_instagram_keeps_locked_out_of_worker_args(
    name: str, fields: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = AsyncMock(return_value={"id": "5"})
    monkeypatch.setattr(photos, "run", run)
    adapter = InstagramConnector()
    args = {**fields, "locked": True}
    result = await adapter.call_tool(name, args, {})
    assert not result["isError"] and args["locked"] is True
    run.assert_awaited_once_with(name, fields, locked=True)
    assert (await adapter.call_tool(name, {**fields, "locked": 1}, {}))["isError"]
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_threads_keeps_locked_local_and_sends_exact_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    grant = {"access_token": "test-token", "expires_at": 9999999999}
    monkeypatch.setattr(repo, "snapshot", AsyncMock(return_value=(1, grant)))
    server = ThreadsServer()
    args = {"text": "Точно <b>так</b>", "reply_to_id": "35", "locked": True}
    async with server.client() as http:
        adapter = ThreadsConnector(http)
        assert (await adapter.call_tool("publish", {**args, "locked": "true"}, {}))["isError"]
        assert not server.calls
        assert not (await adapter.call_tool("publish", args, {}))["isError"]
    payload = server.calls[0][2]
    assert payload["reply_to_id"] == "35" and payload["text"] == args["text"]
    assert "locked" not in payload and args["locked"] is True
