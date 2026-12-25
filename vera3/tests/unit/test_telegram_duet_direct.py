"""Direct sends: only with the owner's separate checkbox, gated, rate-limited and reported to him."""
from __future__ import annotations

import asyncio
import json

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramServerError,
)
from bot_telegram import duet_approval
from ingestor_telegram import duet_dialogs
from sqlalchemy import select
from telegram_duet_support import bearer, connect, register, revoke, rpc
from test_telegram_duet_approval import OWNER, BotDouble
from test_telegram_duet_userbot import CHAT, TEXT, audit_rows, in_process_apps, invoke
from vera_shared import crypto
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_direct, duet_usage
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.office.policy.action import Decision

pytestmark = pytest.mark.asyncio
LONG = "synthetic direct text " * 10


_ids = iter(range(10_000))


async def direct(apps, headers, text=TEXT, chat_id=CHAT, request_id=None):
    request_id = request_id or f"synthetic-{next(_ids):05d}"
    return await apps.private.post("/duet/send_direct", headers=headers, json={
        "chat_id": chat_id, "text": text, "request_id": request_id})


async def notices():
    async with get_session() as db:
        return (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status.like("direct_%")))).all()


async def test_notice_about_a_direct_send_comes_at_any_hour_once(monkeypatch, sqlite_db, owner_night):
    async with in_process_apps(monkeypatch) as apps:
        await direct(apps, bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"]))
        bot = BotDouble()
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1


async def test_owner_checkbox_alone_grants_direct_sending(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        assert duet.DIRECT not in (await connect(apps.public, apps.client_id, send=True))["scope"].split()
        both = (await connect(apps.public, apps.client_id, send=False, direct=True))["scope"].split()
        assert duet.DIRECT in both and duet.SEND not in both


async def test_direct_send_goes_out_once_audits_no_text_and_notifies_owner(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id, direct=True))["access_token"]
        result = await invoke(apps, token, "send", chat_id=CHAT, text=LONG, request_id="first-send-1")
        send_id = result.pop("send_id")
        assert result == {"status": "sent", "chat_id": CHAT, "message_id": 42, "owner_notice": "queued"}
        status = await invoke(apps, token, "send_status", pending_id=send_id)
        assert status == {"pending_id": send_id, "status": "sent", "message_id": 42,
                          "owner_notice": "queued"}
        again = await invoke(apps, token, "send", chat_id=CHAT, text=LONG, request_id="first-send-1")
        assert again == {"status": "sent", "chat_id": CHAT, "message_id": 42, "send_id": send_id,
                         "owner_notice": "queued", "replayed": True}
        assert apps.telegram.sends == [(CHAT, LONG, {"reply_to": None, "parse_mode": None,
                                                     "link_preview": False})]
        action, = apps.actions
        assert action.actor == duet.ACTOR and action.facts.live_send and action.facts.trust_class == "agent"
        row, = (r for r in await audit_rows() if r.tool == "send_direct")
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
        delivered = await invoke(apps, token, "send_status", pending_id=send_id)
        assert delivered["status"] == "sent" and delivered["owner_notice"] == "delivered"
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1


async def test_without_direct_scope_points_to_prepare_and_sends_nothing(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id, send=True))["access_token"]
        result = (await rpc(apps.public, duet.PATH, token, "tools/call", name="telegram_send",
                            arguments={"chat_id": CHAT, "text": TEXT,
                                       "request_id": "no-scope-1"})).json()["result"]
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
        assert [(n.status, n.text) for n in await notices()] == [(duet_direct.UNKNOWN, None)]


async def test_concurrent_retries_with_one_request_id_send_once(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        results = await asyncio.gather(*[direct(apps, headers, request_id="same-request")
                                         for _ in range(4)])
        assert len(apps.telegram.sends) == 1
        codes = sorted(r.status_code for r in results)
        assert codes.count(200) >= 1 and set(codes) <= {200, 409}
        other = await direct(apps, headers, text="different", request_id="same-request")
        assert other.status_code == 409 and len(apps.telegram.sends) == 1


async def test_bookkeeping_failure_after_telegram_is_not_a_retry(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])

        async def broken(*args, **kwargs):
            raise RuntimeError("synthetic database outage")

        monkeypatch.setattr(duet_direct, "mark_sent", broken)
        monkeypatch.setattr(duet_usage, "finish", broken)
        first = await direct(apps, headers, request_id="db-fails-after")
        assert first.status_code == 200
        body = first.json()
        body.pop("send_id")
        assert body == {"status": "sent", "chat_id": CHAT, "message_id": 42,
                        "owner_notice": "not_recorded"}
        retry = await direct(apps, headers, request_id="db-fails-after")
        assert retry.status_code == 409 and len(apps.telegram.sends) == 1


async def test_lost_telegram_answer_is_unknown_and_never_resent(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        apps.telegram.fail_send = True
        lost = await direct(apps, headers, request_id="lost-answer")
        assert lost.status_code == 502
        apps.telegram.fail_send = False
        retry = await direct(apps, headers, request_id="lost-answer")
        assert retry.status_code == 409 and "check_history" in retry.json()["detail"]
        assert len(apps.telegram.sends) == 1
        stored, = await notices()
        assert stored.status == duet_direct.UNKNOWN


async def test_refused_before_telegram_frees_the_request_id(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])

        async def block(action):
            return Decision(allowed=False)

        monkeypatch.setattr(duet_dialogs, "check_action", block)
        assert (await direct(apps, headers, request_id="blocked-first")).status_code == 403
        assert not await notices()

        async def allow(action):
            return Decision(allowed=True)

        monkeypatch.setattr(duet_dialogs, "check_action", allow)
        assert (await direct(apps, headers, request_id="blocked-first")).status_code == 200
        assert len(apps.telegram.sends) == 1


async def test_owner_notice_goes_out_once_even_if_recording_it_fails(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        assert (await direct(apps, headers, request_id="notice-once")).status_code == 200

        async def broken(*args, **kwargs):
            raise RuntimeError("synthetic database outage")

        monkeypatch.setattr(duet_direct, "shown", broken)
        bot = BotDouble()
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1


async def test_owner_notice_is_retried_when_telegram_refused_it(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id, direct=True))["access_token"])
        assert (await direct(apps, headers, request_id="notice-retry")).status_code == 200
        bot = BotDouble()
        sent = bot.send_message

        async def refused(*args, **kwargs):
            bot.send_message = sent
            raise TelegramBadRequest(method=None, message="synthetic refusal")

        bot.send_message = refused
        await duet_approval.sync(bot, OWNER)
        await duet_approval.sync(bot, OWNER)
        assert len(bot.sent) == 1
        stored, = await notices()
        assert stored.status == duet_direct.SHOWN


@pytest.mark.parametrize("lost", [TelegramNetworkError(method=None, message="synthetic timeout"),
                                  TelegramServerError(method=None, message="synthetic 502"),
                                  TimeoutError("synthetic timeout")])
async def test_owner_notice_with_no_answer_is_unknown_and_never_resent(monkeypatch, sqlite_db, lost):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id, direct=True))["access_token"]
        send_id = (await invoke(apps, token, "send", chat_id=CHAT, text=TEXT,
                                request_id="notice-lost"))["send_id"]
        bot, attempts = BotDouble(), []

        async def no_answer(*args, **kwargs):
            attempts.append(args)
            raise lost

        bot.send_message = no_answer
        for _ in range(3):
            await duet_approval.sync(bot, OWNER)
        assert len(attempts) == 1
        status = await invoke(apps, token, "send_status", pending_id=send_id)
        assert status["status"] == "sent" and status["owner_notice"] == "unknown"
        stored, = await notices()
        assert stored.status == duet_direct.NOTICE_UNKNOWN and stored.text is None
