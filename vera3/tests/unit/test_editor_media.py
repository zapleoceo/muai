"""One post per week through the real Hub endpoints, the bot and the userbot. Telegram is synthetic."""
from __future__ import annotations

import hashlib
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from bot_telegram import duet_approval, own_messages
from dashboard.console.department import editor_hub, editor_media
from dashboard.console.studio_team import scheduler
from dashboard.console.studio_team import state as st
from editor_kit import (
    CAPTION,
    EDITION,
    LINK,
    PLANNED,
    install,
    post,
    ready_cover,
    stored,
)
from fastapi import HTTPException
from ingestor_telegram import duet_standing
from test_telegram_duet_approval import OWNER
from test_telegram_hub import APPROVAL, add_agent, apps, call, payload
from test_telegram_upload import Files, parts
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_pending as pending

pytestmark = pytest.mark.asyncio
CHANNEL = "@aibeernhatrang"
VISIBLE = CAPTION.replace(LINK, "OpenAI")


class Hub:
    """The Hub client of the editor over the in-process Hub. `lose` drops the reply after the work is done."""

    def __init__(self, a: SimpleNamespace) -> None:
        self.a, self.calls, self.lose = a, [], None

    async def call(self, tool: str, **args: object) -> dict:
        self.calls.append(tool)
        reply = await call(self.a, tool, agent=duet.EDITOR, **args)
        result = reply.json()["result"]
        if self.lose == tool:
            self.lose = None
            raise httpx.ReadTimeout("lost")
        if reason := editor_hub._refusal(reply.json(), result):
            raise editor_hub.Refused(reason)
        return payload(reply)


@asynccontextmanager
async def running(monkeypatch):
    install(monkeypatch)
    async with apps(monkeypatch) as a:
        monkeypatch.setattr(duet_standing, "_now", lambda: PLANNED)
        await add_agent(duet.EDITOR, allow=("personal/telegram",))
        double = Hub(a)
        monkeypatch.setattr(editor_hub, "call", double.call)
        await ready_cover()
        yield double


async def test_owner_gets_photo_with_hidden_link_once_and_the_receipt_is_kept(sqlite_db, monkeypatch, caplog) -> None:
    async with running(monkeypatch) as hub:
        caplog.set_level(logging.DEBUG)
        await post()
        bot = Files()
        for _ in range(4):
            await editor_media.advance()
            await own_messages.deliver_queued(bot, OWNER)
        [(kind, peer, _, photo, options)] = bot.files
        assert (kind, peer, options["caption"]) == ("photo", OWNER, VISIBLE)
        [entity] = options["caption_entities"]
        assert (entity.type, entity.offset, entity.length) == ("text_link", 0, 6)
        assert entity.url == "https://openai.com/index/launch"
        row = await post(request_id="again")
        assert row["state"] == "sent" and row["receipt"]["message_id"] == 72
        assert row["receipt"]["photo_sha256"] == hashlib.sha256(photo).hexdigest()
        assert hub.calls.count("telegram_send_prepare") == 1 and not await parts()
        assert VISIBLE not in caplog.text and CAPTION not in caplog.text


async def test_channel_post_waits_for_the_hub_rules_and_goes_to_the_pinned_id(sqlite_db, monkeypatch) -> None:
    async with running(monkeypatch) as hub:
        await post(CHANNEL)
        await editor_media.advance()
        await editor_media.advance()
        row = await stored(CHANNEL)
        assert (row["state"], row["delivery"]) == ("prepared", "pending") and not hub.a.telegram.sends
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert await pending.decide(row["pending"], bot.next_id, True) == "approved"
        hub.a.telegram.upload_file = AsyncMock(return_value="file")
        hub.a.telegram.send_file = AsyncMock(return_value=SimpleNamespace(id=42))
        await hub.a.private.post("/duet/execute", json={"pending_id": row["pending"]}, headers={"X-Duet-Approval": APPROVAL})
        args, sent = hub.a.telegram.send_file.await_args
        assert args[0] == -22 and sent["caption"] == VISIBLE
        assert [(e.offset, e.length, e.url) for e in sent["formatting_entities"]] == [
            (0, 6, "https://openai.com/index/launch")]
        await editor_media.advance()
        assert (await stored(CHANNEL))["receipt"]["message_id"] == 42


@pytest.mark.parametrize("lost", ["telegram_upload_part", "telegram_send_prepare", "telegram_send_status"])
async def test_lost_reply_never_makes_a_second_post(sqlite_db, monkeypatch, lost) -> None:
    async with running(monkeypatch) as hub:
        await post()
        hub.lose = lost
        bot = Files()
        for _ in range(6):
            await editor_media.advance()
            await own_messages.deliver_queued(bot, OWNER)
        assert len(bot.files) == 1 and (await stored())["receipt"]["message_id"] == 72


async def test_refusal_after_a_lost_reply_is_left_to_a_person(sqlite_db, monkeypatch) -> None:
    async with running(monkeypatch) as hub:
        await post()
        hub.lose = "telegram_send_prepare"
        await editor_media.advance()
        assert (await stored())["state"] == "preparing"
        monkeypatch.setattr(editor_hub, "call", AsyncMock(side_effect=editor_hub.Refused("grant_changed")))
        for _ in range(3):
            await editor_media.advance()
        assert (await stored())["state"] == "unconfirmed" and editor_hub.call.await_count == 1


@pytest.mark.parametrize("status,state", [("unknown", "unconfirmed"), ("sent", "unconfirmed"),
                                          ("expired", "failed"), ("cancelled", "failed")])
async def test_outcome_without_a_receipt_is_final(sqlite_db, monkeypatch, status, state) -> None:
    async with running(monkeypatch):
        await post()
        await editor_media.advance()
        monkeypatch.setattr(editor_hub, "call", AsyncMock(return_value={"status": status, "message_id": None}))
        for _ in range(3):
            await editor_media.advance()
        assert (await stored())["state"] == state and editor_hub.call.await_count == 1


async def test_only_two_destinations_with_pinned_ids(sqlite_db, monkeypatch) -> None:
    async with running(monkeypatch) as hub:
        await post(CHANNEL)
        for value in ("", "22", "abc"):
            monkeypatch.setenv("BEER_AI_CHANNEL_ID", value)
            await editor_media.advance()
            assert "BEER_AI_CHANNEL_ID" in (await stored(CHANNEL))["error"]
        assert not hub.calls


async def test_post_waits_for_its_cover_and_does_not_outlive_the_week(sqlite_db, monkeypatch) -> None:
    async with running(monkeypatch) as hub:
        image = editor_media.editor_cover.image
        monkeypatch.setattr(editor_media.editor_cover, "image", AsyncMock(return_value=None))
        await post()
        await editor_media.advance()
        assert (await stored())["state"] == "queued" and not hub.calls
        monkeypatch.setattr(editor_media.editor_cover, "image", image)
        monkeypatch.setattr(st, "clock", lambda: "2027-01-02T04:00:00+00:00")
        await editor_media.advance()
        assert (await stored())["state"] == "failed" and not hub.calls


async def test_same_week_keeps_the_first_text(sqlite_db, monkeypatch) -> None:
    async with running(monkeypatch):
        await post()
        with pytest.raises(HTTPException) as conflict:
            await post(caption=CAPTION + "b")
        assert conflict.value.status_code == 409


def shown(units: int) -> str:
    return LINK + "a" * (units - 6)


@pytest.mark.parametrize("caption,valid", [
    (shown(899), False), (shown(900), True), (shown(1024), True), (shown(1025), False),
    (LINK + "🍺" * 509, True), (LINK + "🍺" * 510, False),
    ("a" * 950, False), (shown(950) + " https://openai.com/x", False), (shown(950) + " [x](http://openai.com)", False),
])
async def test_caption_length_and_hidden_links(caption: str, valid: bool) -> None:
    if valid:
        editor_media.check_caption(caption)
        return
    with pytest.raises(HTTPException) as error:
        editor_media.check_caption(caption)
    assert error.value.status_code == 422


async def test_studio_loop_runs_the_handler(sqlite_db, monkeypatch) -> None:
    handler = AsyncMock()
    monkeypatch.setattr(editor_media, "advance", handler)
    monkeypatch.setattr(scheduler, "nightly_tick", AsyncMock())
    monkeypatch.setattr(scheduler.worker, "tick", AsyncMock())
    await scheduler.tick(schedule=False)
    handler.assert_awaited_once()


async def test_without_a_key_nothing_leaves_the_server(sqlite_db, monkeypatch) -> None:
    install(monkeypatch)
    monkeypatch.delenv("EDITOR_HUB_TOKEN", raising=False)
    monkeypatch.setattr(editor_hub.httpx, "AsyncClient", lambda **_: pytest.fail("network"))
    await ready_cover()
    await post()
    await editor_media.advance()
    assert (await stored())["state"] == "queued" and "ключ редактора" in (await stored())["error"]


@pytest.mark.parametrize("status,body,refused", [
    (401, {}, True), (500, {}, False), (200, {"error": {"code": -32602, "message": "unknown tool"}}, True),
    (200, {"error": {"code": -32000}}, False),
    (200, {"result": {"isError": True, "content": [{"text": "x Telegram operation declined: rate_limited (HTTP 429)"}]}}, True),
    (200, {"result": {"isError": True, "content": [{"text": "Telegram unavailable; check history"}]}}, False)])
async def test_hub_client_tells_a_refusal_from_an_unknown_outcome(monkeypatch, status, body, refused) -> None:
    monkeypatch.setenv("EDITOR_HUB_TOKEN", "synthetic")
    client, seen = httpx.AsyncClient, []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["params"]["name"])
        return httpx.Response(status, json=body)
    monkeypatch.setattr(editor_hub.httpx, "AsyncClient",
                        lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    with pytest.raises(HTTPException) as error:
        await editor_hub.call("telegram_send_status", pending_id="x")
    assert isinstance(error.value, editor_hub.Refused) is refused
    assert seen == ["personal__telegram__telegram_send_status"]


async def test_late_retry_keeps_the_planned_edition(sqlite_db, monkeypatch) -> None:
    from dashboard.console.department import factories, worker
    install(monkeypatch, now="2027-01-02T04:30:00+00:00")  # the next Saturday has already come
    event = {"source": "schedule", "created": "2027-01-02T04:30:00+00:00",
             "data": {"payload": {"scheduled_at": PLANNED.isoformat()}}}
    order = {"scene": "s" * 20, "headline": "Late"}
    action = {"tool": "editor.cover", "args": order}
    grants = {"documents": [], "tools": ["editor.cover"]}
    outcome, _ = await worker._call(event, action, "ticket", grants)
    assert outcome["result"]["edition"] == EDITION
    stranger = {**event, "source": "telegram"}  # an outside event cannot choose the week
    assert worker.planned(stranger).isoformat() == event["created"]
    with pytest.raises(HTTPException) as error:
        await factories.execute("editor.cover", order, "ticket")
    assert error.value.status_code == 422
