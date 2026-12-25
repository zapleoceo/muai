"""Просьба из входящих доходит до «сделано», а деньги, люди, удаление и доступ ждут владельца."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import bot, brain
from dashboard.console import office_pm
from dashboard.console.inbox import dispatch, rapid
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import _format_event
from office_pm_helpers import subscription
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from test_inbox_routing import here
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import agent_answer, outbound
from vera_shared.office.outbound import DOT, Actor, Message, SendRefused
from vera_shared.office.pm_consent import owner_decides, question_needs_owner
from vera_shared.office.request_terms import OWNER_WAITS, from_owner, terms
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.room import questions, tasks

ROOM, CARD = "main", "vera-inbox-1"
CHAT = {"role": "user", "private": True, "sender_id": OWNER_TG_ID, "forwarded": False}
STRANGER = {"direction": "received", "author_role": "counterparty", "sender_id": 7, "chat_id": 7}


@pytest.mark.parametrize(("source", "meta", "owner"), [
    ("vera_chat", CHAT, True),
    ("vera_chat", {**CHAT, "sender_id": 7}, False),
    ("vera_chat", {**CHAT, "forwarded": True}, False),
    ("vera_chat", {**CHAT, "forwarded": None}, False),
    ("vera_chat", {**CHAT, "role": "vera"}, False),
    ("voice_command", {"author_role": "self"}, True),
    ("voice_command", {"author_role": "unverified"}, False),
    ("voice", {"author_role": "self"}, False),
    ("claude_chat", {"author_role": "self"}, False),
    ("telegram", STRANGER, False),
    ("manual", None, False),
])
def test_only_the_source_proves_the_owner(source, meta, owner):
    assert from_owner(source, meta) is owner


@pytest.mark.parametrize("sender", ["Owner <owner@example.test>", '"owner@example.test" <other@example.com>'])
def test_a_letter_with_the_address_of_the_owner_is_not_his_order(sender):
    """Разбор почты сам называет такое письмо своим: он сравнивает только адрес отправителя."""
    parsed = _format_event("owner@example.test", {"id": "m1", "payload": {"headers": [
        {"name": "From", "value": sender}, {"name": "To", "value": "owner@example.test"}]}})
    assert parsed["metadata_"]["author_role"] == "self"
    assert not from_owner(parsed["source"], parsed["metadata_"])


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, object()])
async def test_the_bot_marks_forwarded_text(monkeypatch, origin):
    monkeypatch.setattr(bot, "OWNER_ID", OWNER_TG_ID)
    monkeypatch.setattr(bot, "ask_brain", AsyncMock(side_effect=brain.BrainError("stop")))
    sent = []

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, _url, *, json, headers):
            sent.append(json)
            return SimpleNamespace(status_code=201)

    monkeypatch.setattr(brain.httpx, "AsyncClient", Client)
    chat = SimpleNamespace(id=OWNER_TG_ID, type="private")
    message = SimpleNamespace(text="Сделай отчёт", chat=chat, from_user=SimpleNamespace(id=OWNER_TG_ID), message_id=5,
                              date=None, reply_to_message=None, forward_origin=origin,
                              reply=AsyncMock(return_value=SimpleNamespace(message_id=6, edit_text=AsyncMock())))
    await bot.on_message(message)
    assert from_owner("vera_chat", sent[0]["metadata"]) is (origin is None)


async def arrive(sqlite_db, *, owner, route, fast=True, brief="Собрать список"):
    await configure()
    source, meta = ("vera_chat", CHAT) if owner else ("telegram", STRANGER)
    await add(sqlite_db, event(1, source=source, meta=meta, project="vera"), here("Acer_Panel"))
    if fast:
        await rapid.process_event(await lease(1), agent=AsyncMock(return_value={"route": route, "brief": brief}))
    else:
        await dispatch.enqueue(1, route, automatic=True, summary=brief)


async def card():
    async with get_session() as db:
        return await db.get(RoomTaskRow, (ROOM, CARD))


async def take():
    return (await tasks.claim(room=ROOM, task_id=CARD, agent="claude", lease_seconds=600))["fencing_token"]


@pytest.mark.asyncio
@pytest.mark.inbox_legacy
@pytest.mark.parametrize("owner", [True, False])
@pytest.mark.parametrize("fast", [True, False])
async def test_reversible_work_reaches_done(sqlite_db, owner, fast):
    await arrive(sqlite_db, owner=owner, route="ops", fast=fast)
    assert (await card()).status == "open" and terms(owner=owner) in (await card()).next_action
    await tasks.release(room=ROOM, task_id=CARD, agent="claude", fencing_token=await take(), status="done")
    assert (await card()).status == "done"


@pytest.mark.asyncio
@pytest.mark.inbox_legacy
@pytest.mark.parametrize("owner", [True, False])
async def test_development_gets_a_real_brief(sqlite_db, monkeypatch, owner):
    broker = subscription(monkeypatch)
    await arrive(sqlite_db, owner=owner, route="tech", brief="Исправить отчёт")
    row = await st.require(office_pm.KIND, CARD)
    assert row["trusted"] is owner and row["by_owner"] is False
    assert await office_pm.tick()
    system = broker.await_args.kwargs["messages"][0]["content"]
    text = (await card()).next_action
    assert "Подготовь ТЗ разработчику" in system and "Критерии" in text
    assert terms(owner=owner) in system and terms(owner=owner) in text


async def waits(question):
    """Исполнитель спросил: карточка стоит, DOT за владельца не отвечает."""
    asked = await questions.ask(room=ROOM, task_id=CARD, agent="claude", fencing_token=await take(), question=question)
    assert (await card()).status == "blocked"
    with pytest.raises(questions.QuestionState, match=agent_answer.REFUSED):
        await agent_answer.submit(ROOM, CARD, asked["qid"], "Да", "dot")
    assert (await card()).status == "blocked"


@pytest.mark.asyncio
@pytest.mark.inbox_legacy
@pytest.mark.parametrize("question", ["Оплатить счёт подрядчика?", "Выдать подрядчику доступ к репозиторию?"])
async def test_money_and_access_for_a_stranger_wait_for_the_owner(sqlite_db, question):
    await arrive(sqlite_db, owner=False, route="ops")
    assert OWNER_WAITS in (await card()).next_action
    await waits(question)


@pytest.mark.asyncio
@pytest.mark.inbox_legacy
@pytest.mark.parametrize("owner", [True, False])
async def test_a_message_to_a_third_person_waits_for_the_owner(sqlite_db, owner):
    """Слова карточки пишет модель, поэтому и по просьбе владельца из чата нужна его кнопка или «да»."""
    await arrive(sqlite_db, owner=owner, route="ops")
    author = Actor("claude", "dev")
    assert not await outbound.prepare(ROOM, CARD, Message("k", "d", "email", "Иван"), author)
    with pytest.raises(SendRefused, match="owner_confirmation_required"):
        await outbound.check(ROOM, CARD, "k", "d", Actor("dot", DOT), ok=True)
    with pytest.raises(SendRefused):
        await outbound.start(ROOM, CARD, "k", author)


@pytest.mark.parametrize("owner", [True, False])
def test_the_terms_do_not_turn_every_question_into_one_for_the_owner(owner):
    step = f"Собрать список. {terms(owner=owner)}"
    assert not question_needs_owner("Какой формат файла выбрать?", "Список", step)
    assert not owner_decides("Какой вариант выбрать?", "Список", step)
    assert owner_decides("Какой вариант выбрать?", "Список", step + " Оплатить счёт.")
