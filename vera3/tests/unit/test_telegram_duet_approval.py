"""Only the owner's button on the bot preview sends, once; every refusal leaves Telegram alone."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from bot_telegram import duet_approval
from sqlalchemy import update
from telegram_duet_support import bearer, connect
from test_telegram_duet_userbot import (
    CHAT,
    TEXT,
    execute,
    in_process_apps,
    owner_approves,
    prepared,
)
from vera_shared.db import duet_pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
OWNER = 123456


class BotDouble:
    def __init__(self):
        self.sent, self.closed, self.next_id = [], [], 500

    async def send_message(self, chat_id, text, **options):
        self.next_id += 1
        self.sent.append((chat_id, text, options))
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup):
        self.closed.append(message_id)


async def _prepared_and_shown(apps, bot):
    pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
    await duet_approval.sync(bot, OWNER)
    return pending_id, bot.next_id


async def test_preview_goes_to_owner_with_buttons_and_owner_press_sends_once(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot, calls = BotDouble(), []

        async def run(pending_id):
            calls.append(pending_id)
            return (await execute(apps, pending_id)).json()["status"]

        pending_id, notice = await _prepared_and_shown(apps, bot)
        chat, html, options = bot.sent[0]
        assert chat == OWNER and "Private title" in html and TEXT in html
        assert [b.callback_data for b in options["reply_markup"].inline_keyboard[0]] == [
            f"td:s:{pending_id}", f"td:c:{pending_id}"]
        assert await duet_approval.press(bot, OWNER, f"td:s:{pending_id}", OWNER, notice, run) == "sent"
        again = await duet_approval.press(bot, OWNER, f"td:s:{pending_id}", OWNER, notice, run)
        assert again == "Уже решено или время вышло." and calls == [pending_id]
        assert len(apps.telegram.sends) == 1 and notice in bot.closed


@pytest.mark.parametrize("who, where", [(999, "notice"), (None, "notice"), (OWNER, "other")])
async def test_press_not_from_owner_or_not_on_preview_changes_nothing(monkeypatch, sqlite_db, who, where):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        pending_id, notice = await _prepared_and_shown(apps, bot)
        message = notice if where == "notice" else notice + 1

        async def never(_pending_id):
            raise AssertionError("must not execute")

        assert await duet_approval.press(bot, OWNER, f"td:s:{pending_id}", who, message, never) in (
            "", "Уже решено или время вышло.")
        assert (await duet_pending.get(pending_id)).status == "pending"
        assert not apps.telegram.sends


async def test_cancel_clears_text_and_blocks_execute(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        pending_id, notice = await _prepared_and_shown(apps, bot)
        toast = await duet_approval.press(bot, OWNER, f"td:c:{pending_id}", OWNER, notice)
        assert toast == "Отменено, ничего не отправлено."
        item = await duet_pending.get(pending_id)
        assert item.status == "cancelled" and item.text is None
        assert (await execute(apps, pending_id)).status_code == 409
        assert not apps.telegram.sends


async def test_expired_preview_is_struck_and_cannot_be_approved(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        pending_id, notice = await _prepared_and_shown(apps, bot)
        async with get_session() as db:
            await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(
                expires_at=utc_naive_now() - timedelta(seconds=1)))
        await duet_approval.sync(bot, OWNER)
        item = await duet_pending.get(pending_id)
        assert item.status == "expired" and item.text is None and notice in bot.closed
        assert not await duet_pending.decide(pending_id, notice, approve=True)
        assert (await execute(apps, pending_id)).status_code == 409
        assert not apps.telegram.sends


async def test_execute_needs_the_approval_secret_and_an_owner_approval(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        for secret in (None, "wrong-secret"):
            assert (await execute(apps, pending_id, secret)).status_code == 401
        assert (await execute(apps, pending_id)).status_code == 409
        await owner_approves(pending_id)
        monkeypatch.setenv("DUET_APPROVAL_SECRET", "")
        assert (await execute(apps, pending_id, "")).status_code == 401
        assert (await duet_pending.get(pending_id)).status == "approved"
        assert not apps.telegram.sends


@pytest.mark.parametrize("tamper", ["text", "chat", "client"])
async def test_changed_or_unbound_pending_is_rejected(monkeypatch, sqlite_db, tamper):
    async with in_process_apps(monkeypatch) as apps:
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        await owner_approves(pending_id)
        values = {"text": {"text": TEXT + "!"}, "chat": {"chat_id": CHAT - 1},
                  "client": {"client_id": "another-client"}}[tamper]
        async with get_session() as db:
            await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(**values))
        assert (await execute(apps, pending_id)).status_code == 409
        item = await duet_pending.get(pending_id)
        assert item.status == "rejected" and item.text is None
        assert not apps.telegram.sends
