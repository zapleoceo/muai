"""Two-step Telegram send: only an owner-confirmed preview, exactly once, goes out."""
from __future__ import annotations

from datetime import timedelta

import pytest
from telegram_duet_support import bearer, connect, revoke
from test_telegram_duet_userbot import CHAT, TEXT, in_process_apps, prepared, send_args
from vera_shared.db import duet_confirm

pytestmark = pytest.mark.asyncio


async def _send(apps, headers, args):
    return await apps.private.post("/duet/send", json=args, headers=headers)


async def test_send_without_prepare_or_confirm_is_refused(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        unprepared = await _send(apps, headers, send_args())
        assert unprepared.status_code == 409 and unprepared.json()["detail"] == "confirm_invalid"
        missing = await _send(apps, headers, {"chat_id": CHAT, "text": TEXT})
        assert missing.status_code == 422
        assert not apps.telegram.sends


async def test_confirm_is_single_use(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        args = await prepared(apps, headers)
        assert (await _send(apps, headers, args)).status_code == 200
        assert (await _send(apps, headers, args)).status_code == 409
        assert len(apps.telegram.sends) == 1


async def test_expired_confirm_is_refused(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        monkeypatch.setattr(duet_confirm, "CONFIRM_TTL", timedelta(seconds=-1))
        response = await _send(apps, headers, await prepared(apps, headers))
        assert response.status_code == 409 and response.json()["detail"] == "confirm_expired"
        assert not apps.telegram.sends


@pytest.mark.parametrize("change", [{"text": TEXT + "!"}, {"chat_id": 11}, {"reply_to": 5}])
async def test_changed_message_is_refused_and_burns_the_confirm(monkeypatch, sqlite_db, change):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        args = await prepared(apps, headers)
        response = await _send(apps, headers, {**args, **change})
        assert response.status_code == 409 and response.json()["detail"] == "confirm_mismatch"
        assert (await _send(apps, headers, args)).status_code == 409
        assert not apps.telegram.sends


async def test_foreign_or_revoked_subject_cannot_confirm(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        tokens = await connect(apps.public, apps.client_id)
        args = await prepared(apps, bearer(tokens["access_token"]))
        assert (await _send(apps, bearer("f" * 43), args)).status_code == 401
        assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
        assert (await _send(apps, bearer(tokens["access_token"]), args)).status_code == 401
        assert not apps.telegram.sends


async def test_prepare_needs_send_scope_and_sends_nothing(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        read = bearer((await connect(apps.public, apps.client_id, send=False))["access_token"])
        response = await apps.private.post("/duet/prepare", json={"chat_id": CHAT, "text": TEXT},
                                           headers=read)
        assert response.status_code == 403
        full = bearer((await connect(apps.public, apps.client_id))["access_token"])
        await prepared(apps, full)
        assert not apps.telegram.sends and not apps.actions
