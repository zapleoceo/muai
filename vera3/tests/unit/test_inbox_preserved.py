"""Что осталось прежним после перехода диспетчера на решение агента, и что правила владельца не фильтр.

Новых фильтров нет: рабочее отделяет policy.work (как и раньше), дубль источника отсекает repo.existing (как раньше),
остальное решает агент по контексту и правилам владельца.
"""
import json

import pytest
from console_kit import client, console_app
from dashboard.console.inbox import dispatch, feed, repo, worker
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_agent import agent, card_from, event
from test_inbox_dispatch import add
from test_inbox_dispatch import event as plain
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow

pytestmark = pytest.mark.asyncio

NEW_TASK = {"action": "new_task", "route": "tech", "brief": "Поправить сборку", "reason": "поручение"}


def recording(seen, answer):
    base = agent(answer)

    async def ask(**kw):
        seen.append({r["id"] for r in json.loads(kw["messages"][1]["content"])["inputs"]})
        return await base(**kw)
    return ask


async def cards(db) -> set[str]:
    async with db() as s:
        return {t.task_id for t in await s.scalars(select(RoomTaskRow))}


async def test_work_messages_never_reach_the_agent_and_get_no_card(sqlite_db, monkeypatch):
    """Разделение личного и рабочего прежнее: policy.work решает до модели, при любом ответе модели."""
    await worker.configure(True)
    work = [_sinos(plain(1)), plain(2, project="itstep"),
            plain(3, source="gmail", account="boss@itstep.org"), plain(4, source="slack")]
    await add(sqlite_db, *work, event(5, "Купить фильтр для воды", chat_id=9, chat_type="user"))
    seen = []
    monkeypatch.setattr(dispatch, "chat_async", recording(seen, lambda r: NEW_TASK))
    await worker.tick()
    assert seen == [{5}]
    assert await cards(sqlite_db) == {"vera-inbox-5"}
    assert {r["id"] for r in await st.rows(repo.RECEIPT)} == {"5"}
    assert {i["id"]: i["decision"] for i in (await feed.inbox("", "", "", ""))["items"]
            if i["id"] != "5"} == {"1": "work", "2": "work", "3": "work", "4": "work"}


async def test_source_with_existing_card_is_not_asked_again(sqlite_db, monkeypatch):
    """Дубль источника: входящее с уже открытой карточкой привязывается без обращения к модели и без второй карточки."""
    await worker.configure(True)
    await add(sqlite_db, event(50, "Исходное поручение", chat_id=7, chat_type="user"),
              RoomTaskRow(room="main", task_id="vera-inbox-50", status="open", created_by="t", title="x",
                          refs=[{"kind": "event", "ref": "50"}]))
    seen = []
    monkeypatch.setattr(dispatch, "chat_async", recording(seen, lambda r: NEW_TASK))
    await worker.tick()
    await worker.tick()
    assert all(50 not in ids for ids in seen)
    assert (await st.find(repo.RECEIPT, "50"))["task_id"] == "vera-inbox-50"
    assert await cards(sqlite_db) == {"vera-inbox-50"}


async def test_repeated_decision_is_idempotent(sqlite_db, monkeypatch):
    """Повтор разбора того же входящего (в том числе после сбоя) не заводит второй карточки."""
    await worker.configure(True)
    await add(sqlite_db, event(1, "Купить фильтр для воды", chat_id=9, chat_type="user"))
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: NEW_TASK))
    await worker.tick()
    rows = await repo.events()
    await dispatch.process(rows)
    await dispatch.process(rows)
    assert await cards(sqlite_db) == {"vera-inbox-1"}
    assert (await dispatch.enqueue(1))["task_id"] == "vera-inbox-1"


async def test_reply_in_same_dialog_goes_to_that_card_not_a_new_one(sqlite_db, monkeypatch):
    await worker.configure(True)
    first, source = card_from(chat=7)
    await add(sqlite_db, first, source, event(60, "Срок до пятницы", chat_id=7, chat_type="user"))
    monkeypatch.setattr(dispatch, "chat_async", agent(
        lambda r: {"action": "fact_to_card", "card": r["candidates"][0]["card"], "reason": "срок"}))
    await worker.tick()
    receipt = await st.find(repo.RECEIPT, "60")
    assert receipt["task_id"] == "vera-inbox-100"
    assert await cards(sqlite_db) == {"vera-inbox-100"}
    async with sqlite_db() as s:
        [fact] = list(await s.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "info")))
        assert fact.task_id == "vera-inbox-100" and "срок" not in fact.body.lower().replace("источник", "")


async def test_card_outside_the_dialog_is_not_a_target(sqlite_db, monkeypatch):
    """Агент не может приписать факт карточке чужого диалога: это вопрос владельцу, а не запись в чужую карточку."""
    await worker.configure(True)
    first, source = card_from(chat=7)
    await add(sqlite_db, first, source, event(60, "Срок до пятницы", chat_id=9, chat_type="user"))
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: {"action": "fact_to_card", "card": "vera-inbox-100"}))
    await worker.tick()
    receipt = await st.find(repo.RECEIPT, "60")
    assert receipt["review"] and not receipt.get("task_id")
    assert await cards(sqlite_db) == {"vera-inbox-100"}


async def test_payment_notice_attaches_to_its_invoice_card_and_moves_no_money(sqlite_db, monkeypatch):
    """Сообщение об оплате: агент видит карточку счёта, факт дописывается в неё, статус не меняется, текста и сумм нет."""
    await worker.configure(True)
    bill = EventRow(id=1, source="telegram", source_event_id="1", content_text="Счёт №14 на 1200 руб", account="userbot",
                    occurred_at=(await _ago()), metadata_={"chat_type": "user", "chat_id": 17, "msg_id": 1},
                    triage_status="done", importance=50, triage_metadata={"needs_action": False})
    await add(sqlite_db, bill)
    key = (await dispatch.enqueue(1, "finance"))["task_id"]
    paid = EventRow(id=2, source="telegram", source_event_id="2", content_text="Оплачено по счёту №14 1 200 ₽",
                    account="userbot", occurred_at=await _ago(0), metadata_={"chat_type": "user", "chat_id": 17, "msg_id": 2},
                    triage_status="done", importance=50, triage_metadata={"needs_action": False})
    await add(sqlite_db, paid)
    monkeypatch.setattr(dispatch, "chat_async", agent(
        lambda r: {"action": "fact_to_card", "card": r["candidates"][0]["card"], "reason": "оплата счёта"}))
    await worker.tick()
    assert (await st.find(repo.RECEIPT, "2"))["task_id"] == key
    async with sqlite_db() as s:
        task = (await s.scalars(select(RoomTaskRow))).one()
        assert task.status == "open"
        [fact] = list(await s.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "info")))
        assert "1200" not in fact.body and "1 200" not in fact.body


async def _ago(minutes=5):
    from datetime import timedelta

    from vera_shared.timeutil import utc_naive_now
    return utc_naive_now() - timedelta(minutes=minutes)


async def test_owner_rule_is_context_not_a_filter(sqlite_db, monkeypatch):
    """Правило «не создавать задач по рабочему» лишь передаётся агенту. Если агент всё же ответил new_task, карточка
    создаётся: фильтра поверх решения агента нет (решение владельца: без новых фильтров)."""
    await worker.configure(True)
    await add(sqlite_db, event(1, "Коллеги из школы просят поправить сборку релиза до пятницы", chat_id=7, chat_type="user"))
    prompts = []

    async def ignoring_the_rule(**kw):
        prompts.append(kw["messages"][0]["content"])
        inputs = json.loads(kw["messages"][1]["content"])["inputs"]
        return json.dumps({"items": [{"id": r["id"], **NEW_TASK} for r in inputs]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ignoring_the_rule)
    await worker.tick()
    assert dispatch.DEFAULT_RULES in prompts[0]
    assert await cards(sqlite_db) == {"vera-inbox-1"}
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "action"


async def test_rules_write_is_behind_console_auth_and_same_origin(sqlite_db):
    """PUT /rules закрыт тем же входом владельца и той же проверкой источника, что и прочие записи пульта."""
    url = "/console/api/inbox/rules"
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.put(url, json={"text": "чужое"})).status_code == 401
        assert (await anon.get(url)).status_code == 401
    async with client(console_app()) as owner:
        foreign = await owner.put(url, json={"text": "с чужого сайта"}, headers={"origin": "https://evil.example"})
        assert foreign.status_code == 403
        assert (await owner.put(url, json={"text": "x" * 2001})).status_code == 422
    assert await dispatch.owner_rules() == dispatch.DEFAULT_RULES
    async with client(console_app()) as owner:
        assert (await owner.put(url, json={"text": " Новое правило "})).json() == {"text": "Новое правило"}
        assert (await owner.get(url)).json() == {"text": "Новое правило"}
    assert await dispatch.owner_rules() == "Новое правило"


def _sinos(row):
    row.content_text = "Релиз SinOS переносим на пятницу"
    return row
