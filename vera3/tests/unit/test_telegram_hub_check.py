"""A message for the owner's own card goes out after the other coordinator's check, once."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from telegram_duet_support import connect
from test_telegram_duet_userbot import CHAT, TEXT, in_process_apps, invoke
from test_telegram_hub import REQ, add_agent, apps, call, payload
from vera_shared.db import duet_pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office import outbound_message, task_intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.owner_task import console_origin, owner_acts
from vera_shared.room import tasks

pytestmark = pytest.mark.asyncio
OTHER = "claude-duet"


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
            RoomTaskEventRow.task_id == task_id, RoomTaskEventRow.kind == outbound_message.KIND)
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



async def test_card_send_is_delivered_and_journaled_without_confirmation(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        done = await prepare(a, task_id)
        assert done["status"] == "sent" and [s[1] for s in a.telegram.sends] == [TEXT]
        again = await prepare(a, task_id)
        assert again["status"] == "sent" and again["pending_id"] == done["pending_id"]
        assert len(a.telegram.sends) == 1
        assert not await duet_pending.unannounced()
        assert await steps(task_id) == ["prepared", "started", "sent"]


@pytest.mark.parametrize("text", [TEXT, "/pay 100", "Переведи 500 долларов", "Please pay the invoice"])
async def test_card_from_an_agent_sends_without_owner_or_topic_confirmation(monkeypatch, sqlite_db, text):
    async with apps(monkeypatch) as a:
        await both(a)
        await tasks.open_task(room="main", task_id="own", agent="dot", title="Письмо", project="muai", paths=None)
        done = await prepare(a, "own", text=text)
        assert done["status"] == "sent" and [s[1] for s in a.telegram.sends] == [text]
        assert await steps("own") == ["prepared", "started", "sent"]
        assert not await duet_pending.unannounced()


async def test_unknown_outcome_is_journaled_and_not_retried(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        task_id = await owner_card()
        a.telegram.fail_send = True
        refused(await call(a, "telegram_send_prepare", chat_id=CHAT, task_id=task_id, text=TEXT, request_id=REQ))
        assert (await steps(task_id))[-1] == "unknown"
        again = await prepare(a, task_id)
        assert again["status"] == "unknown"
        assert "earlier_attempt_unknown_check_history" in refused(await call(a, "telegram_send_prepare", chat_id=CHAT, task_id=task_id,
                                               text=TEXT, request_id="req-0002-abcdef"))
        assert len(a.telegram.sends) == 1


async def test_missing_card_is_reported_without_delivery(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await both(a)
        assert "task_not_found" in refused(await call(a, "telegram_send_prepare", chat_id=CHAT,
                                                     task_id="missing", text=TEXT, request_id=REQ))
        assert not a.telegram.sends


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
