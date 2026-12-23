"""A message to the owner himself reaches him through the bot as it is: no buttons, no send as him."""
from __future__ import annotations

import pytest
from aiogram.exceptions import TelegramNetworkError
from bot_telegram import duet_approval
from telegram_duet_support import bearer, connect
from test_telegram_duet_approval import OWNER, BotDouble
from test_telegram_duet_userbot import CHAT, in_process_apps, invoke
from vera_shared.db import duet_direct, duet_pending

pytestmark = pytest.mark.asyncio
TEXT = "Список <дел>:\n" + "1. проверить & закрыть\n" * 10


async def _token(apps, **scopes):
    return (await connect(apps.public, apps.client_id, **scopes))["access_token"]


async def test_prepared_text_for_the_owner_is_delivered_as_it_is(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token, bot = await _token(apps), BotDouble()
        made = await invoke(apps, token, "send_prepare", chat_id=OWNER, text=TEXT)
        assert made["status"] == "queued" and "no approval" in made["next"]
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        assert bot.sent == [(OWNER, TEXT, {"parse_mode": None})] and not apps.telegram.sends
        status = await invoke(apps, token, "send_status", pending_id=made["pending_id"])
        assert status == {"pending_id": made["pending_id"], "status": "sent", "message_id": bot.next_id}
        assert (await duet_pending.get(made["pending_id"])).text is None


async def test_direct_text_for_the_owner_goes_through_the_bot_once(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token, bot = await _token(apps, direct=True), BotDouble()
        args = {"chat_id": OWNER, "text": TEXT, "request_id": "to-owner-1"}
        first = await invoke(apps, token, "send", **args)
        assert first["status"] == "queued" and first["message_id"] is None
        assert (await invoke(apps, token, "send", **args)) == {**first, "replayed": True}
        await duet_approval.sync(bot, OWNER)
        assert bot.sent == [(OWNER, TEXT, {"parse_mode": None})] and not apps.telegram.sends
        again = await invoke(apps, token, "send", **args)
        assert again["status"] == "sent" and again["message_id"] == bot.next_id


async def test_unknown_outcome_is_not_repeated(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token, bot = await _token(apps), BotDouble()
        made = await invoke(apps, token, "send_prepare", chat_id=OWNER, text=TEXT)

        async def lost(*_args, **_options):
            raise TelegramNetworkError(method=None, message="timeout")

        deliver, bot.send_message = bot.send_message, lost
        await duet_approval.sync(bot, OWNER)
        bot.send_message = deliver
        await duet_approval.sync(bot, OWNER)
        assert not bot.sent
        status = await invoke(apps, token, "send_status", pending_id=made["pending_id"])
        assert status["status"] == "unknown"


async def test_other_people_still_need_the_owners_button(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        made = await invoke(apps, await _token(apps), "send_prepare", chat_id=CHAT, text=TEXT)
        await duet_approval.sync(bot, OWNER)
        (_, html, options), = bot.sent
        assert made["status"] == "pending" and "просит отправить" in html and options["reply_markup"]
        assert (await duet_pending.get(made["pending_id"])).status == "pending"


async def test_text_that_cannot_fit_one_message_is_refused(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer(await _token(apps, direct=True))
        for path, chars, extra in (("prepare", 1751, {}), ("send_direct", 2049, {"request_id": "long-one-1"})):
            response = await apps.private.post(f"/duet/{path}", headers=headers, json={
                "chat_id": CHAT, "text": "😀" * chars, **extra})
            assert response.status_code == 422
        assert not await duet_direct.unshown() and not await duet_pending.unannounced()
