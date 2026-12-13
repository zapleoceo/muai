"""Direct sends: only with the owner's separate checkbox, gated, rate-limited and reported to him."""
from __future__ import annotations

import json

import pytest
from bot_telegram import duet_approval
from ingestor_telegram import duet_dialogs
from sqlalchemy import select
from telegram_duet_support import bearer, connect, register, revoke, rpc
from test_telegram_duet_userbot import CHAT, TEXT, audit_rows, in_process_apps, invoke
from test_telegram_duet_approval import OWNER, BotDouble
from vera_shared import crypto
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_direct
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.office.policy.action import Decision

pytestmark = pytest.mark.asyncio
LONG = "synthetic direct text " * 10


async def direct(apps, headers, text=TEXT, chat_id=CHAT):
    return await apps.private.post("/duet/send_direct", json={"chat_id": chat_id, "text": text},
                                   headers=headers)


async def notices():
    async with get_session() as db:
        return (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status.in_((duet_direct.NOTICE, duet_direct.SHOWN))))).all()


async def test_owner_checkbox_alone_grants_direct_sending(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        assert duet.DIRECT not in (await connect(apps.public, apps.client_id, send=True))["scope"].split()
        both = (await connect(apps.public, apps.client_id, send=False, direct=True))["scope"].split()
        assert duet.DIRECT in both and duet.SEND not in both


async def test_direct_send_goes_out_once_audits_no_text_and_notifies_owner(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id, direct=True))["access_token"]
        result = await invoke(apps, token, "send", chat_id=CHAT, text=LONG)
        assert result == {"status": "sent", "chat_id": CHAT, "message_id": 42, "owner_notified": True}
        assert apps.telegram.sends == [(CHAT, LONG, {"reply_to": None, "parse_mode": None,
                                                     "link_preview": False})]
        action, = apps.actions
        assert action.actor == duet.ACTOR and action.facts.live_send and action.facts.trust_class == "agent"
        row, = [r for r in await audit_rows() if r.tool == "send_direct"]
        assert row.status == "sent" and row.args == {} and row.after == {"message_id": 42}
        assert LONG[:20] not in json.dumps([row.args, row.after])
        stored, = await notices()
        assert stored.text.startswith(crypto.ENCRYPTED_PREFIX) and LONG[:20] not in stored.text
        bot = BotDouble()
        await duet_approval.sync(bot, OWNER)
        (chat, html, options), = bot.sent
        assert chat == OWNER and "Private title" in html and "без подтверждения" in html
        assert LONG[:duet_direct.PREVIEW_CHARS] in html and LONG not in html and not options
        stored, = await notices()
        assert stored.status == duet_direct.SHOWN and stored.text is None
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1


async def test_without_direct_scope_points_to_prepare_and_sends_nothing(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id, send=True))["access_token"]
        result = (await rpc(apps.public, duet.PATH, token, "tools/call", name="telegram_send",
                            arguments={"chat_id": CHAT, "text": TEXT})).json()["result"]
        assert result["isError"] and "telegram_send_prepare" in json.dumps(result)
        assert (await direct(apps, bearer(token))).status_code == 403
        assert not apps.telegram.sends and not await notices()


async def test_foreign_or_missing_bearer_never_reaches_telegram(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id, direct=True))["access_token"]
        for headers in [{}, bearer("m" * 40), bearer("r" * 40), {"Authorization": "Basic x"}]:
            assert (await direct(apps, headers)).status_code == 401
        other = await register(apps.public)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", other)
        assert (await direct(apps, bearer(token))).status_code == 401
        assert apps.telegram.account_checks == 0 and not apps.telegram.sends


async def test_revoke_before_or_during_the_send_stops_it(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        tokens = await connect(apps.public, apps.client_id, direct=True)
        assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
        assert (await direct(apps, bearer(tokens["access_token"]))).status_code == 401

        tokens = await connect(apps.public, apps.client_id, direct=True)

        async def revoke_during_policy(action):
            assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
            return Decision(allowed=True)

        monkeypatch.setattr(duet_dialogs, "check_action", revoke_during_policy)
        assert (await direct(apps, bearer(tokens["access_token"]))).status_code in (401, 403)
        assert not apps.telegram.sends and not await notices()
        assert [r.status for r in await audit_rows() if r.tool == "send_direct"] == ["denied"]


@pytest.mark.parametrize(("per_minute", "per_day", "reason"),
                         [("2", "100", "direct_send_limit_per_minute"),
                          ("100", "2", "direct_send_limit_per_day")])
async def test_rate_limits_per_connector_survive_a_fresh_grant(monkeypatch, sqlite_db,
                                                               per_minute, per_day, reason):
    monkeypatch.setenv("TELEGRAM_DUET_DIRECT_PER_MINUTE", per_minute)
    monkeypatch.setenv("TELEGRAM_DUET_DIRECT_PER_DAY", per_day)
    async with in_process_apps(monkeypatch) as apps:
        first = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        assert (await direct(apps, first)).status_code == 200
        second = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        assert (await direct(apps, second)).status_code == 200
        refused = await direct(apps, second)
        assert refused.status_code == 429 and refused.json()["detail"] == reason
        assert len(apps.telegram.sends) == 2


async def test_no_secret_no_notice_no_send(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        monkeypatch.delenv("DUET_APPROVAL_SECRET")
        refused = await direct(apps, headers)
        assert refused.status_code == 503 and refused.json()["detail"] == "owner_notice_unconfigured"
        assert not apps.telegram.sends


async def test_policy_block_and_telegram_failure_are_reported_without_text(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])

        async def block(action):
            return Decision(allowed=False)

        monkeypatch.setattr(duet_dialogs, "check_action", block)
        assert (await direct(apps, headers)).status_code == 403
        assert not apps.telegram.sends

        async def allow(action):
            return Decision(allowed=True)

        monkeypatch.setattr(duet_dialogs, "check_action", allow)
        apps.telegram.fail_send = True
        failed = await direct(apps, headers)
        assert failed.status_code == 502 and TEXT not in failed.text
        assert [r.status for r in await audit_rows() if r.tool == "send_direct"] == ["denied", "unknown"]
        assert not await notices()
