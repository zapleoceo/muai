"""Only the owner's button on the bot preview sends, once; every refusal leaves Telegram alone."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from bot_telegram import duet_approval
from ingestor_telegram import duet_dialogs
from sqlalchemy import select, update
from telegram_duet_support import bearer, connect, revoke
from test_telegram_duet_userbot import (
    CHAT,
    TEXT,
    execute,
    in_process_apps,
    owner_approves,
    prepared,
)
from vera_shared import crypto
from vera_shared.db import duet_pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.office.policy.action import Decision
from vera_shared.owner_mail import policy
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_awake")]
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
        assert await duet_pending.decide(pending_id, notice, approve=True) == "stale"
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
        forged = crypto.encrypt(TEXT + "!", secret=duet_pending._key())
        values = {"text": {"text": forged}, "chat": {"chat_id": CHAT - 1},
                  "client": {"client_id": "another-client"}}[tamper]
        async with get_session() as db:
            await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(**values))
        assert (await execute(apps, pending_id)).status_code == 409
        item = await duet_pending.get(pending_id)
        assert item.status == "rejected" and item.text is None
        assert not apps.telegram.sends


async def test_revoke_between_prepare_and_press_voids_the_send(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        tokens = await connect(apps.public, apps.client_id)
        pending_id = await prepared(apps, bearer(tokens["access_token"]))
        await duet_approval.sync(bot, OWNER)
        assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200

        async def never(_pending_id):
            raise AssertionError("must not execute")

        toast = await duet_approval.press(bot, OWNER, f"td:s:{pending_id}", OWNER, bot.next_id, never)
        assert toast == "Не отправлено: доступ Claude Duet к Telegram отозван."
        item = await duet_pending.get(pending_id)
        assert item.status == "revoked" and item.text is None
        assert not apps.telegram.sends


async def test_revoke_between_press_and_execute_voids_the_send(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        tokens = await connect(apps.public, apps.client_id)
        pending_id = await prepared(apps, bearer(tokens["access_token"]))
        await owner_approves(pending_id)
        assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
        assert (await execute(apps, pending_id)).status_code == 409
        item = await duet_pending.get(pending_id)
        assert item.status == "revoked" and item.text is None
        assert not apps.telegram.sends


async def test_text_is_stored_encrypted_and_never_plain(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        async with get_session() as db:
            raw = await db.scalar(select(DuetPendingSend.text).where(DuetPendingSend.id == pending_id))
        assert raw.startswith(crypto.ENCRYPTED_PREFIX) and TEXT not in raw
        assert (await duet_pending.get(pending_id)).text == TEXT
        monkeypatch.setenv("DUET_APPROVAL_SECRET", "another-secret")
        assert (await duet_pending.get(pending_id)).text is None


async def test_prepare_refuses_without_approval_secret(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        monkeypatch.setenv("DUET_APPROVAL_SECRET", "")
        response = await apps.private.post("/duet/prepare", json={"chat_id": CHAT, "text": TEXT},
                                           headers=headers)
        assert response.status_code == 503
        async with get_session() as db:
            assert (await db.scalar(select(DuetPendingSend.id))) is None


def test_migration_keeps_the_table_from_the_read_only_role():
    sql = (Path(__file__).resolve().parents[2] / "infra" / "migrations"
           / "080_telegram_duet_pending.sql").read_text(encoding="utf-8")
    assert "REVOKE ALL ON telegram_duet_pending FROM vera_ro" in sql
    assert not re.search(r"^\s*GRANT\s", sql, flags=re.IGNORECASE | re.MULTILINE)


@pytest.mark.parametrize("void", ["revoked", "expired"])
async def test_last_gate_right_before_telegram(monkeypatch, sqlite_db, void):
    async with in_process_apps(monkeypatch) as apps:
        tokens = await connect(apps.public, apps.client_id)
        pending_id = await prepared(apps, bearer(tokens["access_token"]))
        await owner_approves(pending_id)

        async def void_during_policy(action):
            if void == "revoked":
                assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
            else:
                async with get_session() as db:
                    await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id)
                                     .values(expires_at=utc_naive_now() - timedelta(seconds=1)))
            return Decision(allowed=True)

        monkeypatch.setattr(duet_dialogs, "check_action", void_during_policy)
        response = await execute(apps, pending_id)
        assert response.status_code == 409 and response.json()["detail"] == f"{void}_before_send"
        item = await duet_pending.get(pending_id)
        assert item.status == void and item.text is None
        assert not apps.telegram.sends


class RefusingBot(BotDouble):
    def __init__(self, *errors):
        super().__init__()
        self.errors, self.tries = list(errors), 0

    async def send_message(self, chat_id, text, **options):
        self.tries += 1
        if self.errors and (error := self.errors.pop(0)):
            raise error
        return await super().send_message(chat_id, text, **options)


async def _older(pending_id, **values):
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(**values))


async def test_preview_without_a_receipt_is_repeated_once_and_the_button_works(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = RefusingBot(TimeoutError(), TimeoutError())
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        for _ in range(3):
            await duet_approval.sync(bot, OWNER)
        assert bot.tries == 1
        await _older(pending_id, notice_message_id=duet_pending._claimed_at(utc_naive_now() - timedelta(seconds=61)))
        for _ in range(3):
            await duet_approval.sync(bot, OWNER)
        assert bot.tries == 2 and not bot.sent
        # Either message may have reached the owner: the button on it still decides.
        assert await duet_pending.decide(pending_id, 77, approve=False) == "cancelled"


async def test_repeated_preview_says_so(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = RefusingBot(TimeoutError())
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        await duet_approval.sync(bot, OWNER)
        # A preview that waited long before it was claimed is not repeated right after the claim.
        await _older(pending_id, created_at=utc_naive_now() - timedelta(minutes=5))
        await duet_approval.sync(bot, OWNER)
        assert bot.tries == 1
        await _older(pending_id, notice_message_id=duet_pending._claimed_at(utc_naive_now() - timedelta(seconds=61)))
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        [(_, html, _)] = bot.sent
        assert duet_approval.REPEAT_NOTE in html
        assert (await duet_pending.get(pending_id)).notice_message_id == bot.next_id


async def test_refused_preview_waits_and_is_shown_later(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        bot = RefusingBot(ConnectionRefusedError())
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        for _ in range(3):
            await duet_approval.sync(bot, OWNER)
        assert bot.tries == 1 and (await duet_pending.get(pending_id)).notice_message_id is None
        duet_approval._refused[pending_id] = (1, utc_naive_now())
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1 and pending_id not in duet_approval._refused


async def test_preview_made_at_night_is_shown_in_the_morning_with_its_full_time(monkeypatch, sqlite_db):
    monkeypatch.setattr(policy, "MORNING", 8)
    monkeypatch.setattr(policy, "EVENING", 22)
    clock = datetime(2026, 12, 22, 16, 0)  # 23:00 for the owner
    for module in (duet_pending, duet_approval):
        monkeypatch.setattr(module, "utc_naive_now", lambda: clock)
    bot = BotDouble()
    async with in_process_apps(monkeypatch) as apps:
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        await duet_approval.sync(bot, OWNER)
        assert not bot.sent
        clock = datetime(2026, 12, 23, 1, 0)
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1
        assert (await duet_pending.get(pending_id)).expires_at == clock + duet_pending.TTL


async def test_failed_step_does_not_stop_the_others(monkeypatch, sqlite_db):
    async def broken(_bot, _owner):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(duet_approval, "_strike_expired", broken)
    async with in_process_apps(monkeypatch) as apps:
        bot = BotDouble()
        await _prepared_and_shown(apps, bot)
        assert len(bot.sent) == 1
