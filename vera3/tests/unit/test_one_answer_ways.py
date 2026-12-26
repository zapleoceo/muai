"""DLV-12: where an answer comes from and where it goes: the mark of the owner, the bot, the Pult, the dispatcher."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from console_kit import client, console_app
from dashboard.console import prompt_feedback
from dashboard.console.financier import event_review
from dashboard.console.inbox import (
    continuity,
    dispatch,
    handover,
    rapid,
    repo,
    revisits,
    routing_gate,
)
from dashboard.console.studio_team import state as st
from server_dispatcher.prompt import build_prompt
from sqlalchemy import select
from test_bot_office_questions import BOT, ask, reply
from test_bot_office_questions import OWNER as OWNER_ID
from test_inbox_dispatch import add
from test_inbox_question_volume import _message, _ready
from test_inbox_recovery import lease
from test_one_answer_rule import DUET, OWNER, _answer, _body, _inbox, _requeue
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskAnswerRow, RoomTaskRow
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import (
    KIND,
    answer_fields,
    read_answer,
    request_clarification,
)
from vera_shared.office import agent_answer, answer_rule
from vera_shared.pult_bridge import ACTOR, SEAT
from vera_shared.room import questions
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
DECISION = "Подтвердить бронь зала на пятницу?"
ASKED = {"project": "personal", "signal_group": "g", "owner_decision": True,
         "owner_context": "Партнёр ждёт решение по брони зала"}


async def _event(content="", n=1, importance=90, project="personal", **triage):
    now = utc_naive_now()
    async with get_session() as db:
        event = EventRow(source="telegram", source_event_id=f"m{n}", metadata_={"chat_id": "15"}, received_at=now,
                         occurred_at=now, content_text=content, importance=importance, triage_status="done",
                         triage_metadata={"needs_action": True, **triage}, project=project)
        db.add(event)
        await db.flush()
        return event.id


async def _request(ident, question=DECISION, **kw):
    async with get_session() as db:
        return await request_clarification(db, ident, question, **{"project": "personal", **kw})


async def _since():
    async with get_session() as db:
        db.add(Item(kind="inbox", id="recovery", body={"since": (utc_naive_now() - timedelta(hours=1)).isoformat()}))


async def _refused(ident, by=DUET):
    with pytest.raises(ValueError, match="решает только Дима"):
        await _answer(ident, "Да", by)
    return True


# ---- 1. The mark of the owner does not depend on the right to send


@pytest.mark.parametrize("extra", [{}, {"signal_group": None}, {"owner_context": None}, {"manual_only": True}])
async def test_the_mark_stays_when_the_bot_may_not_send(sqlite_db, extra):
    ident = await _event(importance=50)
    assert await _request(ident, **{**ASKED, **extra})
    body = await _body(ident)
    assert body["owner_decision"] is True and body["delivery"] == "manual"
    assert await _refused(ident)
    assert not await office.send_next(send := AsyncMock(return_value=1), OWNER_ID, BOT)
    send.assert_not_awaited()
    assert await _answer(ident, "Да")


async def test_a_grouped_question_keeps_the_mark_and_only_one_is_sent(sqlite_db):
    await _since()
    ids = [await _event(n=n) for n in (1, 2)]
    for ident in ids:
        assert await _request(ident, **ASKED)
    first, second = [await _body(i) for i in ids]
    assert first["delivery"] == "pending" and (second["delivery"], second["grouped_with"]) == ("manual", str(ids[0]))
    assert second["owner_decision"] is True
    send = AsyncMock(return_value=7)
    assert await office.send_next(send, OWNER_ID, BOT) and not await office.send_next(send, OWNER_ID, BOT)
    send.assert_awaited_once()
    for ident in ids:
        assert await _refused(ident)


@pytest.mark.parametrize("delivery", ["manual", "sent", "pending", "rejected"])
async def test_a_repeated_request_adds_the_mark_and_sends_nothing(sqlite_db, delivery):
    await _since()
    ident = await _event()
    assert await _request(ident)
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        item.body = {**item.body, "delivery": delivery, "retry_at": "2020-01-01"}
    assert await _request(ident, **ASKED)
    assert (await _body(ident))["owner_decision"] is True and await _refused(ident)
    assert not await office.send_next(send := AsyncMock(), OWNER_ID, BOT)
    send.assert_not_awaited()


async def test_the_dispatcher_passes_the_mark_even_without_a_delivery(sqlite_db):
    ident = await _event()
    async with get_session() as db:
        await routing_gate.question(db, {"id": ident}, {"route": "ask", "question": DECISION, "owner_decision": True})
    assert (await _body(ident))["owner_decision"] is True


# ---- 2. What the message is about


OWNERS = [
    ("Какой вариант выбрать?", "Счёт на 500 USD. А: оплатить сейчас, Б: оплатить потом"),
    ("А или Б?", "Продлить подписку на год или на месяц"),
    ("Соглашаемся?", "Предлагаем оплатить аренду 1000$ до пятницы"),
    ("Подтверждаем?", "Просят выдать доступ к серверу"),
    ("Делаем так, как он просит?", "Удалите все данные на сервере"),
]
#: Work questions. Money, access or people in the message do not make them the owner's.
WORK = [
    ("В каком проекте вести?", "Счёт на 500 USD за хостинг, оплатить до пятницы"),
    ("К какому проекту отнести?", "Оплатить аренду 1000$ до пятницы"),
    ("Какой проект выбрать?", "Счёт на оплату рекламы, 300 евро"),
    ("Какую категорию взять?", "Чек из магазина, оплачено 40 USD"),
    ("Какой формат даты выбрать в отчёте?", "Отчёт о расходах за месяц"),
    ("К какой карточке привязать?", "Клиент оплатил заказ, просит выслать чек"),
    ("Какую операцию и сумму учитывать по этому событию?", "Перевод 300, комиссия банка"),
    ("Это повтор вчерашнего письма?", "Напоминание об оплате подписки"),
    ("На какой день поставить напоминание?", "Оплата налога до 20 числа"),
    ("Это личное или рабочее?", "Договор аренды офиса"),
    ("Какой вариант выбрать?", "А: созвон в среду, Б: созвон в четверг"),
    ("Соглашаемся?", "Предлагают перенести созвон на четверг"),
]


async def _as(by):
    return SEAT.set({"session": "DOT", "instance": "i"} if by == "dot" else None)


@pytest.mark.parametrize("by", [DUET, "dot"])
@pytest.mark.parametrize("question,content", OWNERS)
async def test_a_bare_choice_is_read_with_the_message(sqlite_db, question, content, by):
    ident = await _event(content)
    await _request(ident, question)
    seat = await _as(by)
    try:
        assert await _refused(ident, by)
    finally:
        SEAT.reset(seat)
    assert await _answer(ident, "Да")


@pytest.mark.parametrize("by", [DUET, "dot"])
@pytest.mark.parametrize("question,content", WORK)
async def test_a_work_question_is_answered_at_once(sqlite_db, question, content, by):
    ident = await _event(content, signals=[{"type": "task", "summary": content}])
    await _request(ident, question)
    seat = await _as(by)
    try:
        assert await _answer(ident, "Так", by)
    finally:
        SEAT.reset(seat)


@pytest.mark.parametrize("question,content", WORK[:4])
async def test_a_question_about_the_project_stays_with_any_agent(sqlite_db, question, content):
    ident = await _event(content)
    await _request(ident, question)
    assert await _answer(ident, "Вера", "codex")


async def test_the_summary_of_the_triage_counts_too(sqlite_db):
    ident = await _event("[photo]", signals=[{"type": "task", "summary": "Счёт к оплате, 500 USD"}])
    await _request(ident, "Какой вариант выбрать?")
    assert await _refused(ident)


# ---- 3. The owner replaces an agent's answer in the usual way


async def _card(acked):
    info = await ask("order", agent="codex", text="Какой формат даты?")
    assert await office.send_next(AsyncMock(return_value=101), OWNER_ID, BOT)
    await agent_answer.submit("main", "order", info["qid"], "ДД.ММ", DUET)
    if acked:
        await questions.ack(room="main", task_id="order", qid=info["qid"], agent="codex",
                            fencing_token=info["fencing_token"])
    return info


async def _answers():
    async with get_session() as db:
        rows = await db.scalars(select(RoomTaskAnswerRow).order_by(RoomTaskAnswerRow.id))
        return [(a.answered_by, a.text) for a in rows]


@pytest.mark.parametrize("acked", [False, True])
async def test_a_reply_to_the_bot_replaces_an_agent_answer(sqlite_db, acked):
    info = await _card(acked)
    message = reply(101, "ГГГГ-ММ-ДД")
    assert await office.handle_reply(message, OWNER_ID, BOT) and await office.handle_reply(message, OWNER_ID, BOT)
    message.reply.assert_awaited_once()
    assert "записан в карточку" in message.reply.await_args.args[0]
    assert await _answers() == [(DUET, "ДД.ММ"), (OWNER, "ГГГГ-ММ-ДД")]
    row, = await questions.questions_of("main", "order")
    assert row["status"] == "answered"
    await questions.ack(room="main", task_id="order", qid=info["qid"], agent="codex", fencing_token=info["fencing_token"])
    late = reply(101, "Ещё", update=502)  # an acked answer of the owner is only added to, as before
    assert await office.handle_reply(late, OWNER_ID, BOT)
    assert "Уточнение добавлено" in late.reply.await_args.args[0] and len(await _answers()) == 2


async def test_a_reply_to_the_bot_replaces_an_inbox_answer(sqlite_db):
    await _since()
    ident = await _event()
    assert await _request(ident, **ASKED)
    send = AsyncMock(return_value=55)
    assert await office.send_next(send, OWNER_ID, BOT)
    async with get_session() as db:  # an answer from before the mark was kept
        item = await db.get(Item, (KIND, str(ident)))
        item.body = {**item.body, "status": "answered", "answer": "Нет", "answered_by": DUET, "answered_at": "2026"}
    message = reply(55, "Да, бронируем")
    assert await office.handle_reply(message, OWNER_ID, BOT)
    body = await _body(ident)
    assert body["answered_by"] == OWNER and body["history"][0]["answered_by"] == DUET


async def test_the_pult_shows_which_answers_can_be_replaced(sqlite_db):
    info = await _card(False)
    async with client(console_app()) as api:
        path = "/console/api/tasks/main/order"
        shown, = (await api.get(path)).json()["questions"]
        assert shown["answered_instead"] == DUET
        assert (await api.post(path + "/answer", json={"qid": info["qid"], "text": "ГГГГ"})).status_code == 200
        shown, = (await api.get(path)).json()["questions"]
        assert shown["answered_instead"] is None and shown["answers"][-1]["by"] == OWNER


async def test_the_inbox_shows_which_answers_can_be_replaced(sqlite_db):
    ident = await _inbox()
    assert await _answer(ident, "Вера", DUET)
    async with client(console_app()) as api:
        async def row():
            items = (await api.get(f"/console/api/inbox?q={ident}")).json()["items"]
            return next(r for r in items if r["event_number"] == str(ident))
        shown = (await row())["agent_answer"]
        assert (shown["by"], shown["answer"]) == (DUET, "Вера")
        sent = await api.post(f"/console/api/inbox/{ident}/clarification", json={"answer": "Это SIM"})
        assert sent.json() == {"accepted": True} and "agent_answer" not in await row()


# ---- 4. An agent's answer goes on with its author


MEMORY = "Все сообщения этой группы — просто читать и сохранять важные факты."


@pytest.mark.parametrize("by", [DUET, OWNER])
async def test_the_dispatch_binds_only_the_words_of_the_owner(sqlite_db, by):
    await _ready()
    event = _message(1, account="fixture")
    event.project, event.content_text = "other", "Payment received"
    event.metadata_.update(is_channel=True, is_group=False)
    await add(sqlite_db, event)
    await _request(1, "К какому проекту относится?")
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "reaction": "payment_notice"})
    assert await _answer(1, MEMORY, by)
    await rapid.process_event(await lease(1, clarification=True, rechecks=3), agent=AsyncMock())
    bound = await st.find(policy.SOURCE_KIND, policy.source_identity("telegram", "fixture", event.metadata_))
    reason = (await st.find(repo.RECEIPT, "1"))["reason"]
    assert bool(bound) == (by == OWNER)
    assert reason == f"По ответу {'владельца' if by == OWNER else 'агента ' + DUET} направлено в память."


@pytest.mark.parametrize("by", [DUET, OWNER])
async def test_a_no_task_answer_binds_only_from_the_owner(sqlite_db, monkeypatch, by):
    learn = AsyncMock(return_value=None)
    monkeypatch.setattr(policy, "record_answer", learn)
    ident = await _event()
    await _request(ident, "Что сделать?")
    await _requeue_or_make(ident)
    assert await _answer(ident, "Ничего не нужно", by)
    learn.reset_mock()
    async with get_session() as db:
        job = await db.get(Item, ("inbox_job", str(ident)))
        job.body = {"id": str(ident), "state": "decided"}
        receipt = await db.get(Item, ("inbox_receipt", str(ident)))
        receipt.body = {"decision": "pending", "answer_unresolved": True, "clarification": True}
        db.add(Item(kind="inbox", id="config", body={"enabled": True}))
    assert await continuity._close(ident)
    assert learn.await_count == (by == OWNER)


async def _requeue_or_make(ident):
    async with get_session() as db:
        db.add(Item(kind="inbox_job", id=str(ident), body={"id": str(ident), "state": "decided"}))
        db.add(Item(kind="inbox_receipt", id=str(ident), body={"decision": "pending"}))


async def test_the_models_get_the_author(sqlite_db, monkeypatch):
    ident = await _inbox()
    assert await _answer(ident, "Учесть", DUET)
    said = await read_answer(ident)
    assert said == {"owner_answer": "Учесть", "answer_agent": DUET}
    # the dispatcher
    item = NS(source="telegram", account=None, kind="message", received_at=None, summary="Чек")
    system, user = build_prompt(NS(text="правила"), item, None, owner_answer="Учесть", answer_agent=DUET).messages()
    data = json.loads(user["content"])
    assert data["owner_answer"] is None and data["agent_answer"] == {"by": DUET, "text": "Учесть"}
    assert answer_rule.AGENT_NOTE in system["content"]
    # the dispatcher of the Pult
    chat = AsyncMock(return_value=('{"items":[{"id":5,"action":"noise"}]}', {}))
    monkeypatch.setattr(dispatch, "chat_async", chat)
    monkeypatch.setattr(dispatch.repo, "available", AsyncMock(return_value=["dot"]))
    monkeypatch.setattr(dispatch, "owner_rules", AsyncMock(return_value=""))
    monkeypatch.setattr(dispatch.context, "packet", AsyncMock(return_value=({"inputs": [{"id": 5}]}, {})))
    monkeypatch.setattr(dispatch.gate, "stamped", AsyncMock(return_value={}))
    await dispatch.decide([{"id": 5, "source": "telegram", "_project_choice": NS(project="personal"),
                            "_policy": NS(prompt="p"), "_review": None, **said}])
    system, user = chat.await_args.kwargs["messages"]
    assert '"agent_answer"' in user["content"] and answer_rule.AGENT_NOTE in system["content"]
    # Financier
    row = {"event_id": ident, "project": "personal", "source": "telegram", "tx_id": None, "money": []}
    system, user = await event_review.question(row, NS(allowed=True, prompt="p"), None)
    data = json.loads(user["content"])
    assert data["owner_answer"] is None and data["agent_answer"]["by"] == DUET
    assert answer_rule.AGENT_NOTE in system["content"]
    assert await _answer(ident, "Не учитывать")  # the owner's words stay his
    system, user = await event_review.question(row, NS(allowed=True, prompt="p"), None)
    data = json.loads(user["content"])
    assert data["owner_answer"] == "Не учитывать" and "agent_answer" not in data
    assert answer_rule.AGENT_NOTE not in system["content"]


@pytest.mark.parametrize("by,text", [(DUET, f"ответил агент {DUET}, не владелец"), (OWNER, "Владелец уже ответил")])
async def test_the_card_names_the_author(sqlite_db, by, text):
    ident = await _inbox()
    row = {"id": ident, "source": "telegram", **answer_fields({"answer": "Да", "answered_by": by})}
    async with get_session() as db:
        key = await handover.open_card(db, row, {"project": "personal", "importance": 10}, handover.OWNER)
    async with get_session() as db:
        step = (await db.get(RoomTaskRow, ("main", key))).next_action
    assert text in step and ("Владелец уже ответил" in step) == (by == OWNER)


async def test_urgent_words_of_an_agent_raise_no_priority(sqlite_db):
    said = answer_fields({"answer": "Срочно сделать", "answered_by": DUET})
    from vera_shared.inbox.clarification import owner_answer
    assert owner_answer(said) is None and owner_answer({**said, "answer_agent": None}) == "Срочно сделать"


@pytest.mark.parametrize("by", [DUET, OWNER])
async def test_an_agent_answer_is_no_example_and_no_feedback_of_the_owner(sqlite_db, by):
    ident = await _event(project="vera")
    assert await _request(ident, "Какой формат даты?", project="vera")
    assert await _answer(ident, "ДД.ММ", by)
    async with get_session() as db:
        await revisits.schedule(db, ident)
    assert bool((await _body(ident)).get("revisit_requested")) == (by == OWNER)
    now = utc_naive_now()
    async with get_session() as db:
        rows = await prompt_feedback._inbox(db, now - timedelta(hours=1), now + timedelta(hours=1), [])
    assert bool(rows) == (by == OWNER)


# ---- 5. A client with a reserved name


@pytest.mark.parametrize("name", ["owner", "hub/owner", "dot-attested", "svc-shop", "pm"])
async def test_a_client_with_a_reserved_name_is_refused(sqlite_db, name):
    ident = await _inbox("Какой формат даты?")
    mark = ACTOR.set(name)
    try:
        with pytest.raises(ValueError, match="решает только Дима"):
            await _answer(ident, "Да")
    finally:
        ACTOR.reset(mark)
    assert (await _body(ident))["status"] == "open"
    await _requeue(ident)
    assert await _answer(ident, "Да", DUET)
