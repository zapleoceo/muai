"""Hub text messages keep their destinations through approval, delivery and crash recovery."""
from __future__ import annotations

from html import unescape
from unittest.mock import AsyncMock

import pytest
from bot_telegram import duet_approval, own_messages
from test_telegram_duet_approval import OWNER, BotDouble
from test_telegram_duet_own import _taken_long_ago
from test_telegram_hub import APPROVAL, CHAT, REQ, add_agent, apps, call, payload
from vera_shared.db import duet_own, duet_pending
from vera_shared.telegram_text import utf16_len
from vera_shared.voice_help import chat_echo
from vera_shared.voice_help.send_policy import REPEAT_NOTE

pytestmark = pytest.mark.asyncio
FIRST = "https://example.org/one?a=1&b=2"
SECOND = "https://example.org/two"
SOURCE = f"🌊 [план 📎]({FIRST}) и [итог]({SECOND}) <ok>"
VISIBLE = "🌊 план 📎 и итог <ok>"


async def test_hub_approval_shows_urls_and_delivers_only_approved_links(monkeypatch, sqlite_db) -> None:
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        args = {"chat_id": CHAT, "text": SOURCE, "request_id": REQ, "reply_to": 5}
        key = payload(await call(a, "telegram_send_prepare", **args))["pending_id"]
        args["text"] = SOURCE.replace(FIRST, SECOND)
        changed = (await call(a, "telegram_send_prepare", **args)).json()["result"]
        assert changed["isError"] and "request_id_reused" in changed["content"][0]["text"]
        bot = BotDouble()
        await duet_approval.sync(bot, OWNER)
        [(peer, preview, options)] = bot.sent
        assert peer == OWNER and SOURCE in unescape(preview) and options["reply_markup"]
        assert not a.telegram.sends
        assert await duet_pending.decide(key, bot.next_id, True) == "approved"
        for _ in range(2):
            await a.private.post("/duet/execute", json={"pending_id": key}, headers={"X-Duet-Approval": APPROVAL})
        [(peer, body, options)] = a.telegram.sends
        assert (peer, body, options["reply_to"]) == (CHAT, VISIBLE, 5)
        assert options["parse_mode"] is None and options["link_preview"] is False
        assert [(e.offset, e.length, e.url) for e in options["formatting_entities"]] == [
            (3, 7, FIRST), (13, 4, SECOND)]


@pytest.mark.parametrize("repeat", [False, True])
async def test_owner_links_follow_the_optional_retry_note(monkeypatch, sqlite_db, repeat: bool) -> None:
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        args = {"chat_id": OWNER, "text": SOURCE, "request_id": REQ}
        key = payload(await call(a, "telegram_send_prepare", **args))["pending_id"]
        assert payload(await call(a, "telegram_send_prepare", **args))["pending_id"] == key
        if repeat:
            assert await duet_own.take(key, OWNER)
            await _taken_long_ago()
        bot = BotDouble()
        await own_messages.deliver_queued(bot, OWNER)
        await own_messages.deliver_queued(bot, OWNER)
        [(peer, body, options)] = bot.sent
        prefix = REPEAT_NOTE if repeat else ""
        assert (peer, body) == (OWNER, prefix + VISIBLE) and not a.telegram.sends
        assert options["parse_mode"] is None and options["link_preview_options"].is_disabled
        shift = utf16_len(prefix)
        assert [(e.type, e.offset, e.length, e.url) for e in options["entities"]] == [
            ("text_link", shift + 3, 7, FIRST), ("text_link", shift + 13, 4, SECOND)]


@pytest.mark.parametrize("echo", [SOURCE, VISIBLE])
async def test_seen_delivery_survives_a_restart_without_a_second_send(monkeypatch, sqlite_db, echo: str) -> None:
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        made = payload(await call(a, "telegram_send_prepare", chat_id=OWNER, text=SOURCE, request_id=REQ))
        assert await duet_own.take(made["pending_id"], OWNER)
        await _taken_long_ago()
        monkeypatch.setattr(chat_echo, "bot_messages", AsyncMock(return_value=[(echo, 42)]))
        bot = BotDouble()
        await own_messages.deliver_queued(bot, OWNER)
        item = await duet_pending.get(made["pending_id"])
        assert not bot.sent and item.status == "sent" and item.message_id == 42
