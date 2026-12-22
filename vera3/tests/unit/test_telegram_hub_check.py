"""A message for the owner's own card goes out after the other coordinator's check, once."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from telegram_duet_support import connect
from test_telegram_duet_userbot import CHAT, TEXT, in_process_apps, invoke
from test_telegram_hub import APPROVAL, REQ, add_agent, apps, call, payload
from vera_shared.db import duet_pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office import outbound, task_intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.owner_task import console_origin, owner_acts
from vera_shared.room import tasks

pytestmark = pytest.mark.asyncio
OTHER = "claude-duet"


@pytest.fixture(autouse=True)
def _test_review_protocol(monkeypatch):
    monkeypatch.setattr(outbound, "_COORDINATOR_SEND_ENABLED", True)


async def owner_card():
    with owner_acts():
        origin = console_origin()
    made = await task_intake.submit(
        OfficePrincipal("office_dashboard", "Vera"), key="c1", title="Встреча", body="Напиши в чат",
        origin=origin, result_recipient={"channel": "console"})
    return made["task_id"]


async def steps(task_id):
    async with get_session() as db:
        rows = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == task_id, RoomTaskEventRow.kind == outbound.KIND)
            .order_by(RoomTaskEventRow.id)))
    assert TEXT not in json.dumps([[r.text, r.data] for r in rows], ensure_ascii=False)
    return [r.data["send"]["step"] for r in rows if (r.data or {}).get("send")]


async def prepare(a, task_id, **extra):
    return payload(await call(a, "telegram_send_prepare", chat_id=CHAT, task_id=task_id,
                              **{"text": TEXT, "request_id": REQ, **extra}))


async def check(a, pending_id, agent=OTHER, **args):
    return await call(a, "telegram_send_check", agent=agent, pending_id=pending_id, **args)


def refused(response):
    result = response.json()["result"]
    assert result["isError"] is True
    return result["content"][0]["text"]


async def both(a):
    await add_agent("dot")
    await add_agent(OTHER)


async def test_checked_message_goes_out_once_without_the_owner(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        ready = await prepare(a, task_id)
        pending_id = ready["pending_id"]
        assert ready["status"] == "checking" and "telegram_send_check" in ready["next"]
        assert await prepare(a, task_id) == ready, "a retry returns the same send"
        assert not await duet_pending.unannounced(), "the owner is not asked"
        assert "author_cannot_check" in refused(await check(a, pending_id, agent="dot"))
        shown = payload(await check(a, pending_id))
        assert shown["text"] == TEXT and shown["author"] == "dot"
        assert "Напиши в чат" in shown["owner_request"]
        assert "hash_mismatch" in refused(await check(a, pending_id, verdict="ok"))
        assert "hash_mismatch" in refused(await check(a, pending_id, verdict="ok", hash="0" * 64))
        assert not a.telegram.sends
        done = payload(await check(a, pending_id, verdict="ok", hash=shown["hash"]))
        assert done["status"] == "sent" and [s[1] for s in a.telegram.sends] == [TEXT]
        assert "not_waiting_for_check" in refused(
            await check(a, pending_id, verdict="ok", hash=shown["hash"]))
        assert len(a.telegram.sends) == 1
        assert await steps(task_id) == ["prepared", "checked", "started", "sent"]


async def test_rejected_message_is_not_sent(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        pending_id = (await prepare(a, task_id))["pending_id"]
        digest = payload(await check(a, pending_id))["hash"]
        done = payload(await check(a, pending_id, verdict="reject", hash=digest, note="не туда"))
        assert done["status"] == "rejected" and not a.telegram.sends
        assert (await duet_pending.get(pending_id)).text is None
        assert await steps(task_id) == ["prepared", "refused"]


async def test_unknown_result_is_not_repeated_without_the_owner(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        pending_id = (await prepare(a, task_id))["pending_id"]
        digest = payload(await check(a, pending_id))["hash"]
        a.telegram.fail_send = True
        assert "check_history" in refused(await check(a, pending_id, verdict="ok", hash=digest))
        assert (await steps(task_id))[-1] == "unknown"
        again = await prepare(a, task_id, request_id="req-0002-abcdef")
        assert again["status"] == "pending", "a repeat waits for the owner's button"


async def test_an_expired_button_does_not_hide_the_unknown_attempt(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        first = (await prepare(a, task_id))["pending_id"]
        early = (await prepare(a, task_id, request_id="req-0002-abcdef"))["pending_id"]
        digest = payload(await check(a, first))["hash"]
        a.telegram.fail_send = True
        refused(await check(a, first, verdict="ok", hash=digest))
        a.telegram.fail_send = False
        seen = payload(await check(a, early))
        assert seen["earlier_unknown"] and seen["earlier_uncertain"][0]["step"] == "unknown"
        assert "earlier_attempt_unknown" in refused(await check(a, early, verdict="ok", hash=digest))
        second = await prepare(a, task_id, request_id="req-0003-abcdef")
        await duet_pending.settle(second["pending_id"], "expired")
        third = await prepare(a, task_id, request_id="req-0004-abcdef", reply_to=3)
        assert second["status"] == third["status"] == "pending"
        assert len(a.telegram.sends) == 1


async def test_a_bot_and_a_command_always_wait_for_the_owner(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        command = await prepare(a, task_id, text="/pay 100")
        a.telegram.bot = True
        to_bot = await prepare(a, task_id, request_id="req-0002-abcdef")
        assert command["status"] == to_bot["status"] == "pending"
        assert "to_bot" not in to_bot["preview"] and not a.telegram.sends


@pytest.mark.parametrize(("sender", "status"), [
    (SimpleNamespace(bot=False), "checking"), (SimpleNamespace(bot=True), "pending"), (None, "pending")])
async def test_a_reply_to_a_bot_or_an_unknown_sender_waits_for_the_owner(
        monkeypatch, sqlite_db, sender, status):
    async with apps(monkeypatch) as a:
        await both(a)
        a.telegram.replied_to = sender
        assert (await prepare(a, await owner_card(), reply_to=3))["status"] == status


async def test_a_reply_to_a_missing_message_waits_for_the_owner(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)

        async def nothing(peer, *, ids):
            return None

        a.telegram.get_messages = nothing
        assert (await prepare(a, await owner_card(), reply_to=3))["status"] == "pending"


async def test_the_checker_sees_that_the_text_was_already_sent(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        first = (await prepare(a, task_id))["pending_id"]
        shown = payload(await check(a, first))
        assert shown["already_sent"] is False
        payload(await check(a, first, verdict="ok", hash=shown["hash"]))
        second = (await prepare(a, task_id, request_id="req-0002-abcdef"))["pending_id"]
        assert payload(await check(a, second))["already_sent"] is True


async def test_an_unknown_send_without_a_card_counts(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        plain = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT, request_id=REQ))
        await duet_pending.settle(plain["pending_id"], "unknown")
        again = await prepare(a, await owner_card(), request_id="req-0002-abcdef")
        assert again["status"] == "pending"


async def test_card_an_agent_opened_keeps_the_owner_button(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        await tasks.open_task(room="main", task_id="own", agent="dot", title="Своя", project="Vera",
                              paths=None)
        pending_id = (await prepare(a, "own"))["pending_id"]
        assert [p.status for p in await duet_pending.unannounced()] == ["pending"]
        assert "not_waiting_for_check" in refused(await check(a, pending_id))
        await duet_pending.announced(pending_id, 777)
        assert await duet_pending.decide(pending_id, 777, approve=True) == "approved"
        sent = await a.private.post("/duet/execute", json={"pending_id": pending_id},
                                    headers={"X-Duet-Approval": APPROVAL})
        assert sent.status_code == 200 and len(a.telegram.sends) == 1
        assert await steps("own") == ["prepared", "started", "sent"]
        missing = await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                             request_id="req-0003-abcdef", task_id="missing")
        assert "task_not_found" in refused(missing)


async def test_lost_rights_and_expiry_stop_a_checked_send(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        pending_id = (await prepare(a, task_id))["pending_id"]
        digest = payload(await check(a, pending_id))["hash"]

        async def no_rights(db, family, scope=None):
            return False

        with monkeypatch.context() as patch:
            patch.setattr(duet_pending, "family_may_send", no_rights)
            assert "expired_or_revoked" in refused(
                await check(a, pending_id, verdict="ok", hash=digest))
        assert not a.telegram.sends and (await steps(task_id))[-1] == "failed"
        assert not await duet_pending.approve_checked(pending_id)


async def test_oauth_connector_cannot_check_or_name_a_card(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as a:
        token = (await connect(a.public, a.client_id, direct=True))["access_token"]
        headers = {"Authorization": "Bearer " + token}
        body = {"pending_id": "0" * 32}
        assert (await a.private.post("/duet/check", json=body, headers=headers)).status_code == 403
        named = {"chat_id": CHAT, "text": TEXT, "task_id": "x"}
        assert (await a.private.post("/duet/prepare", json=named, headers=headers)).status_code == 422
        task_id = await owner_card()
        sent = await invoke(a, token, "send", chat_id=CHAT, text=TEXT, request_id=REQ,
                            task_id=task_id)
        assert sent["status"] == "sent" and await steps(task_id) == ["sent"]
        direct = {"chat_id": CHAT, "text": TEXT, "request_id": "req-0009-abcdef", "task_id": "none"}
        assert (await a.private.post("/duet/send_direct", json=direct,
                                     headers=headers)).status_code == 404


async def test_owner_button_still_required_when_coordinator_rollout_is_disabled(monkeypatch, sqlite_db):
    monkeypatch.setattr(outbound, "_COORDINATOR_SEND_ENABLED", False)
    async with apps(monkeypatch) as a:
        await both(a)
        ready = await prepare(a, await owner_card())
        assert ready["status"] == "pending"
        assert "not_waiting_for_check" in refused(await check(a, ready["pending_id"], verdict="ok"))
        assert not a.telegram.sends
