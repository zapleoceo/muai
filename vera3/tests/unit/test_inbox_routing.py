"""Единая очередь проверяется на локальных событиях, без сетевых каналов."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from dashboard.console import office_pm, studio_tasks
from dashboard.console.inbox import dispatch, feed, repo, selection, worker
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from office_pm_helpers import subscription
from sqlalchemy import select
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import fitness
from vera_shared.timeutil import utc_naive_now

# Путь отката: пакетный разбор worker.tick (INBOX_TRIAGE=legacy).
pytestmark = [pytest.mark.asyncio, pytest.mark.inbox_legacy]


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
        # Агент читает все новые входящие, а не только отмеченные триажем.
        assert sorted(r["id"] for r in rows) == [2, 3, 7]
        return {2: {"route": "memory"}, 3: {"route": "noise"}, 7: {"route": "research", "brief": "Проверить срок"}}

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
    assert fitness.direct_role("Подготовить ответ") == "reply"
    assert fitness.direct_role("Сверить оплату") == "finance"
    assert fitness.direct_role("Сравнить результаты") == "research"


async def test_direct_repeat_real_claim_and_close(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    await add(sqlite_db, here("Acer_Panel"))
    data = {"title": "Исправить пульт", "goal": "Проверить на телефоне", "project": "Vera", "priority": 2}
    a, b = await asyncio.gather(*(studio_tasks.create_office_task(
        studio_tasks.NewTask(**data, client_id=ch * 32)) for ch in "ab"))
    assert a["task_id"] == b["task_id"] and a["created"] != b["created"]

    assert await office_pm.tick()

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


@pytest.mark.parametrize("project", ["SinOS", "sintegrum", "ITSTEP"])
async def test_manual_it_step_task_is_refused_without_card(sqlite_db, project):
    with pytest.raises(HTTPException) as refused:
        await studio_tasks.create_office_task(studio_tasks.NewTask(
            title="Отчёт", goal="Собрать", project=project, client_id="d" * 32))
    assert refused.value.status_code == 409 and "только в Jira" in refused.value.detail
    async with sqlite_db() as db:
        assert not (await db.scalars(select(Task))).all()
    assert not await st.find(repo.RECEIPT, "studio-" + "d" * 32)


async def test_manual_task_allows_work_mentions(sqlite_db):
    result = await studio_tasks.create_office_task(studio_tasks.NewTask(
        title="Обновить отчёт", goal="Перенести IT STEP", project="Vera", client_id="c" * 32))
    assert result["created"]
    async with sqlite_db() as db:
        card = (await db.scalars(select(Task))).one()
        assert card.project == "Vera" and card.next_action == "Перенести IT STEP"


def telegram(n, body, **meta):
    row = event(n, account="userbot", action=False,
                meta={"chat_type": "user", "chat_id": 17, "msg_id": n, **meta})
    row.content_text = body
    return row


def agent(answer):
    async def ask(**kw):
        inputs = json.loads(kw["messages"][1]["content"])["inputs"]
        return json.dumps({"items": [{"confidence": 0.97, "id": r["id"], **answer(r)} for r in inputs]}), {}
    return ask


async def test_payment_candidate_goes_to_agent_and_fact_lands_in_card(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, telegram(1, "Счёт №14 на 1200 руб"))
    key = (await dispatch.enqueue(1, "finance"))["task_id"]
    await add(sqlite_db, telegram(2, "Оплачено по счёту №14 1 200 ₽"), telegram(5, "Оплатил 1200 руб", chat_id=18))
    seen = {}

    def answer(row):
        seen[row["id"]] = row
        if row.get("candidates"):
            return {"action": "fact_to_card", "card": row["candidates"][0]["card"], "reason": "оплата счёта"}
        return {"action": "ask_owner", "question": "К какому счёту относится оплата?"}

    monkeypatch.setattr(dispatch, "chat_async", agent(answer))
    await worker.tick()
    assert [c["card"] for c in seen[2]["candidates"]] == [key] and "совпадает" in seen[2]["candidates"][0]["why"]
    assert seen[2]["refs"] == ["14", "1200 rub"] and not seen[5].get("candidates")
    data = {r["id"]: r for r in (await feed.inbox("telegram", "", "", ""))["items"]}
    assert data["2"]["task"]["task_id"] == key and not data["2"]["review"] and "оплата счёта" in data["2"]["reason"]
    assert data["5"]["review"] and not data["5"]["task"] and "К какому счёту" in data["5"]["reason"]
    async with sqlite_db() as db:
        task = (await db.scalars(select(Task))).one()
        assert task.status == "open" and task.lease_holder is None
        [fact] = list(await db.scalars(select(Message).where(Message.status == "info")))
        assert fact.task_id == key and "event:2" in fact.body


async def test_two_candidate_cards_are_shown_and_agent_may_ask(sqlite_db, monkeypatch):
    await worker.configure(True)
    bill = telegram(1, "Счёт на 100 руб")
    bill.occurred_at -= timedelta(minutes=1)
    await add(sqlite_db, bill, telegram(2, "Оплатил 100 руб"),
              *(Task(room="main", task_id=key, status="open", created_by="test", title=key,
                     refs=[{"kind": "event", "ref": "1"}]) for key in ("bill-a", "bill-b")))
    seen = {}

    def answer(row):
        seen[row["id"]] = row
        return {"action": "ask_owner" if row["id"] == 2 else "memory", "question": "Какой из двух счетов?"}

    monkeypatch.setattr(dispatch, "chat_async", agent(answer))
    await worker.tick()
    assert sorted(c["card"] for c in seen[2]["candidates"]) == ["bill-a", "bill-b"]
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
        return {1: {"route": "ops", "brief": "Проверить проект"}}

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
