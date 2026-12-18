"""Единая очередь проверяется на локальных событиях, без сетевых каналов."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from dashboard.console import studio_tasks
from dashboard.console.inbox import dispatch, feed, repo, selection, worker
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def here(name, agent="dot", minutes=1):
    return Message(room="main", message_id="here-" + name, from_session=name, from_agent=agent,
                   body="here", created_at=utc_naive_now() - timedelta(minutes=minutes))


async def test_new_non_action_decisions_no_replay_and_no_jira(sqlite_db, monkeypatch):
    await add(sqlite_db, event(1, action=False, at=utc_naive_now() - timedelta(days=1)))
    await worker.configure(True)
    await add(sqlite_db, event(2, action=False), event(3, action=False, importance=0),
              event(4, project="itstep"), event(5, status="hidden"),
              event(6, action=False, meta={"direction": "sent"}),
              event(7, source="manual", action=False, nature="my_intent"),
              event(8, status="media_pending"))

    async def decide(rows, job):
        assert [r["id"] for r in rows] == [7]
        return {7: {"confidence": 90, "route": "research", "brief": "Проверить срок"}}

    monkeypatch.setattr(dispatch, "decide", decide)
    await worker.tick()
    await worker.tick()
    assert {r["id"]: r["decision"] for r in await st.rows(repo.RECEIPT)} == {
        "2": "memory", "3": "noise", "7": "action"}
    data = await feed.inbox("", "", "", "")
    assert {m["id"]: m["decision"] for m in data["items"]} == {
        "1": "memory", "2": "memory", "3": "noise", "4": "work", "7": "action", "8": "pending"}
    assert all(m["reason"] for m in data["items"])
    assert data["counts"]["unclaimed"] == 1


async def test_profile_project_load_freshness_and_trusted_sender(sqlite_db):
    await add(sqlite_db, here("Acer_Vera"), here("Acer_Panel"), here("Acer_SIM", minutes=16),
              here("Acer_Office", agent="unknown"), here("Acer_AIbroker"), here("Acer_Inbox"))
    assert (await selection.select_executor("Vera", "tech", "Обновить пульт"))[0] == "Acer_Panel"
    assert (await selection.select_executor("AIbroker", "tech", "Проверить очередь"))[0] == "Acer_AIbroker"
    assert (await selection.select_executor("Office", "finance", ""))[0] == "Acer_Inbox"
    for project in ("Office", "SIM"):
        assert (await selection.select_executor(project, "tech", "Проверить сборку"))[0] == selection.PM
    await add(sqlite_db, Task(room="main", task_id="busy", created_by="test", status="in_progress",
                              holder_session="Acer_Panel", lease_holder="dot",
                              lease_until=utc_naive_now() + timedelta(minutes=1)))
    assert (await selection.select_executor("Vera", "tech", "Пульт"))[0] == "Acer_Vera"
    assert selection.project_for("other", "Исправить AIbroker") == "AIbroker"
    assert selection.direct_role("Подготовить ответ") == "reply"
    assert selection.direct_role("Сверить оплату") == "finance"
    assert selection.direct_role("Сравнить результаты") == "research"


async def test_direct_repeat_real_claim_and_close(sqlite_db):
    await add(sqlite_db, here("Acer_Panel"))
    data = {"title": "Исправить пульт", "goal": "Проверить на телефоне", "project": "Vera", "priority": 2}
    a, b = await asyncio.gather(*(studio_tasks.create_office_task(
        studio_tasks.NewTask(**data, client_id=ch * 32)) for ch in "ab"))
    assert a["task_id"] == b["task_id"] and a["created"] != b["created"]
    with pytest.raises(HTTPException):
        await studio_tasks.create_office_task(studio_tasks.NewTask(
            **{**data, "goal": "Перенести IT STEP"}, client_id="c" * 32))

    async def view():
        [item] = (await feed.inbox("office", "", "", ""))["items"]
        assert "Прямое поручение" in item["reason"]
        return item["task"]

    initial = await view()
    assert initial["responsible"] == "Acer_Panel" and initial["holder"] is None
    assert initial["state"] == "unassigned"
    async with sqlite_db() as db:
        request = (await db.scalars(select(Message).where(Message.status == "request"))).one()
        assert request.task_id == a["task_id"] and request.to_agent == "dot"
        card = (await db.scalars(select(Task))).one()
        card.status, card.lease_holder, card.holder_session = "in_progress", "dot", "Acer_Panel"
        card.lease_until = utc_naive_now() + timedelta(minutes=5)
        card.last_progress_at = utc_naive_now()
    current = await view()
    assert current["state"] == "in_progress" and current["holder"] == "Acer_Panel" and current["progress_at"]
    async with sqlite_db() as db:
        card = (await db.scalars(select(Task))).one()
        card.status, card.lease_holder, card.lease_until = "done", None, None
    assert (await view())["state"] == "done"
    for ch in "ab":
        replay = await studio_tasks.create_office_task(studio_tasks.NewTask(**data, client_id=ch * 32))
        assert not replay["created"] and replay["task_id"] == a["task_id"]


def telegram(n, body, **meta):
    row = event(n, account="userbot", action=False,
                meta={"chat_type": "user", "chat_id": 17, "msg_id": n, **meta})
    row.content_text = body
    return row


async def test_payment_match_and_discrepancy_stay_in_one_card(sqlite_db):
    await worker.configure(True)
    await add(sqlite_db, telegram(1, "Счёт №14 на 1200 руб"))
    key = (await dispatch.enqueue(1, "finance"))["task_id"]
    await add(sqlite_db, telegram(2, "Оплачено по счёту №14 1 200 ₽"),
              telegram(3, "Оплатил 100 USD", reply_to_msg_id=1),
              telegram(4, "Оплатил 100 USD", reply_to_msg_id=1),
              telegram(5, "Оплатил 1200 руб", chat_id=18),
              telegram(6, "Оплачено 1200 руб", chat_type="chat", sender_id=23),
              telegram(7, "Оплатил 1200 руб", chat_type=None),
              telegram(8, "Оплатил 1200 руб", external_reply=True))
    await worker.tick()
    await worker.tick()
    data = {r["id"]: r for r in (await feed.inbox("telegram", "", "", ""))["items"]}
    assert data["2"]["task"]["task_id"] == key and not data["2"]["review"]
    assert "совпали" in data["2"]["reason"]
    assert data["3"]["task"]["task_id"] == key and data["3"]["review"]
    assert all(data[n]["review"] and not data[n]["task"] for n in ("5", "6", "7", "8"))
    async with sqlite_db() as db:
        task = (await db.scalars(select(Task))).one()
        assert task.status == "open" and task.lease_holder is None
        messages = list(await db.scalars(select(Message)))
        assert sorted(m.status for m in messages) == ["info", "request"]
        assert all(m.task_id == key and "1200" not in m.body and "USD" not in m.body for m in messages)


async def test_payment_with_two_cards_for_one_source_requires_review(sqlite_db):
    await worker.configure(True)
    await add(sqlite_db, telegram(1, "Счёт на 100 руб"), telegram(2, "Оплатил 100 руб"),
              *(Task(room="main", task_id=key, status="open", created_by="test",
                     refs=[{"kind": "event", "ref": "1"}]) for key in ("bill-a", "bill-b")))
    await worker.tick()
    receipt = await st.find(repo.RECEIPT, "2")
    assert receipt["review"] and receipt["task_id"] is None
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(Message)))


async def test_free_private_text_without_flag_bot_excluded_and_delayed_triage(sqlite_db, monkeypatch):
    await worker.configure(True)
    user = {"role": "user", "private": True, "chat_id": 40}
    await add(sqlite_db, event(1, source="vera_chat", action=False, meta=user, status="processing"),
              event(2, source="vera_chat", meta={**user, "role": "vera"}),
              event(3, source="vera_chat", meta={**user, "private": False}))
    observed = []

    async def decide(rows, job):
        observed.extend(r["id"] for r in rows)
        return {1: {"confidence": 90, "route": "tech", "brief": "Проверить проект"}}

    monkeypatch.setattr(dispatch, "decide", decide)
    await worker.tick()
    assert not observed
    async with sqlite_db() as db:
        (await db.get(repo.E, 1)).triage_status = "done"
    await worker.tick()
    await worker.tick()
    assert observed == [1]
    [item] = (await feed.inbox("vera", "", "", ""))["items"]
    assert item["task"]["task_id"] == "vera-inbox-1"
