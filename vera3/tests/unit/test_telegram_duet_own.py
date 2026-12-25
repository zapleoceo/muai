"""A message to the owner himself reaches him through the bot as it is: no buttons, no send as him."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from bot_telegram import duet_approval, own_messages
from sqlalchemy import select, update
from telegram_duet_support import bearer, connect, revoke
from test_telegram_duet_approval import OWNER, BotDouble
from test_telegram_duet_userbot import CHAT, in_process_apps, invoke
from vera_mcp import telegram_hub_tools, telegram_tools
from vera_shared.db import duet_direct, duet_own, duet_pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.owner_mail import policy
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.send_policy import REPEAT_NOTE

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_awake")]
TEXT = "Список <дел>:\n" + "1. проверить & закрыть\n" * 10


async def _token(apps, **scopes):
    return (await connect(apps.public, apps.client_id, **scopes))["access_token"]


async def test_prepared_text_for_the_owner_is_delivered_as_it_is(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token, bot = await _token(apps), BotDouble()
        made = await invoke(apps, token, "send_prepare", chat_id=OWNER, text=TEXT)
        assert made["status"] == "queued" and "Do not repeat" in made["next"]
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        assert bot.sent == [(OWNER, TEXT, {"parse_mode": None})] and not apps.telegram.sends
        status = await invoke(apps, token, "send_status", pending_id=made["pending_id"])
        assert status["status"] == "sent" and status["message_id"] == bot.next_id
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


@pytest.mark.parametrize("name, extra", [("send_prepare", {}), ("send", {"request_id": "to-owner-2"})])
async def test_revoke_before_the_bots_pass_stops_the_message(monkeypatch, sqlite_db, name, extra):
    async with in_process_apps(monkeypatch) as apps:
        tokens, bot = await connect(apps.public, apps.client_id, direct=True), BotDouble()
        made = await invoke(apps, tokens["access_token"], name, chat_id=OWNER, text=TEXT, **extra)
        assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
        await duet_approval.sync(bot, OWNER)
        item = await duet_pending.get(made.get("pending_id") or made["send_id"])
        assert item.status == "revoked" and item.text is None and not bot.sent


@pytest.mark.parametrize("change", ["owner", "recipient", "text"])
async def test_text_never_reaches_a_changed_recipient(monkeypatch, sqlite_db, change):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        made = await invoke(apps, await _token(apps), "send_prepare", chat_id=OWNER, text=TEXT)
        owner = OWNER + 1 if change == "owner" else OWNER
        forged = {"owner": {}, "recipient": {"chat_id": CHAT},
                  "text": {"payload_hash": "0" * 64}}[change]
        if forged:
            async with get_session() as db:
                await db.execute(update(DuetPendingSend).values(**forged))
        await duet_approval.sync(bot, owner)
        item = await duet_pending.get(made["pending_id"])
        assert item.status == "rejected" and item.text is None and not bot.sent


async def test_clear_refusal_waits_and_a_day_old_message_expires(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        made = await invoke(apps, await _token(apps), "send_prepare", chat_id=OWNER, text=TEXT)

        async def busy(*_args, **_options):
            raise TelegramRetryAfter(method=None, message="busy", retry_after=1)

        bot.send_message = busy
        await duet_approval.sync(bot, OWNER)
        assert await duet_own.queued() == [made["pending_id"]]
        async with get_session() as db:
            await db.execute(update(DuetPendingSend).values(expires_at=utc_naive_now()))
        await duet_approval.sync(bot, OWNER)
        item = await duet_pending.get(made["pending_id"])
        assert item.status == "expired" and item.text is None


async def test_card_gets_the_action_and_the_outcome_without_the_text(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        now = utc_naive_now()
        async with get_session() as db:
            db.add(RoomTaskRow(room="main", task_id="card", created_by="dot", title="t", status="open",
                               created_at=now, updated_at=now))
        token, bot = await _token(apps, direct=True), BotDouble()
        await invoke(apps, token, "send", chat_id=OWNER, text=TEXT, request_id="to-owner-3", task_id="card")
        await duet_approval.sync(bot, OWNER)
        async with get_session() as db:
            events = (await db.scalars(select(RoomTaskEventRow).order_by(RoomTaskEventRow.id))).all()
        assert [e.data["send"]["step"] for e in events] == ["started", "sent"]
        assert not any(TEXT[:6] in f"{e.text}{e.data}" for e in events)


async def test_the_tool_says_when_it_delivers():
    assert "sends nothing by itself" in telegram_tools.telegram_send_prepare.__doc__
    assert "this call DOES deliver" in telegram_tools.telegram_send_prepare.__doc__
    assert "this call DOES deliver" in telegram_hub_tools.telegram_send_prepare.__doc__


async def test_message_that_expires_after_it_was_listed_is_not_sent(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        made = await invoke(apps, await _token(apps), "send_prepare", chat_id=OWNER, text=TEXT)
        listed = await duet_own.queued()
        async with get_session() as db:
            await db.execute(update(DuetPendingSend).values(expires_at=utc_naive_now()))

        async def stale_list():
            return listed

        monkeypatch.setattr(duet_own, "queued", stale_list)
        await own_messages.deliver_queued(bot, OWNER)
        item = await duet_pending.get(made["pending_id"])
        assert item.status == "expired" and item.text is None and not bot.sent


async def _taken_long_ago():
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).values(decided_at=utc_naive_now() - timedelta(minutes=6)))


async def test_bot_stopped_before_the_receipt_repeats_once_with_a_note(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        made = await invoke(apps, await _token(apps), "send_prepare", chat_id=OWNER, text=TEXT)
        assert await duet_own.take(made["pending_id"], OWNER)
        await duet_approval.sync(bot, OWNER)
        assert not bot.sent
        await _taken_long_ago()
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        assert [text for _, text, _ in bot.sent] == [REPEAT_NOTE + TEXT]
        assert (await duet_pending.get(made["pending_id"])).status == "sent"


async def test_message_seen_in_the_chat_is_not_repeated(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        made = await invoke(apps, await _token(apps), "send_prepare", chat_id=OWNER, text=TEXT)
        assert await duet_own.take(made["pending_id"], OWNER)
        await _taken_long_ago()
        monkeypatch.setattr(own_messages, "shown_since", AsyncMock(return_value=41))
        await duet_approval.sync(bot, OWNER)
        assert not bot.sent and (await duet_pending.get(made["pending_id"])).status == "sent"


@pytest.mark.parametrize("answer", [False, True])
async def test_at_night_only_an_answer_to_the_owner_is_delivered(monkeypatch, sqlite_db, answer):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        await invoke(apps, await _token(apps), "send_prepare", chat_id=OWNER, text=TEXT,
                     **({"reply_to": 5} if answer else {}))
        monkeypatch.setattr(policy, "EVENING", 0)
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == answer
        monkeypatch.setattr(policy, "EVENING", 24)
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1
