"""The owner's new answer reaches whoever works by the agent's one, and an agent's words are never shown as the owner's."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from bot_telegram.office_receipts import REPLY
from console_kit import client, console_app
from dashboard.console import office_pm as pm
from dashboard.console import pm_brief_role
from dashboard.console.department import store, worker
from dashboard.console.financier import event_outcome, event_queue
from dashboard.console.inbox import continuity
from dashboard.console.studio_team import state as st
from office_pm_helpers import pm_turn, subscription
from sqlalchemy import func, select
from test_bot_office_questions import BOT, reply
from test_bot_office_questions import OWNER as OWNER_ID
from test_business_reports import ORDINARY, bind, hand_over
from test_inbox_dispatch import add
from test_inbox_no_task_answer import CLEAR, STUCK
from test_inbox_recovery import lease
from test_inbox_routing import here
from test_one_answer_rule import DUET, OWNER, _answer, _body, _inbox
from test_pm_engine import BRIEF, broker  # noqa: F401 — a fixture
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import (
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox import business, jobs
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.policy import SOURCE_KIND, ProjectChoice
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.office import answer_rule

pytestmark = pytest.mark.asyncio
NEW = "Нет, выгрузку делаем в формате CSV"
DOT_SEAT = {"session": "DOT", "instance": "i"}


# ---- 1. A short question without a subject waits for the owner until its kind is named


SHORT = ["Удалить?", "Удаляем её?", "Можно удалить?", "Удалить или оставить?", "Готово. Удалить?", "Отправить?",
         "Отправляем ему?", "Отправляем ему сейчас?", "Ответить ему?", "Письмо клиенту готово. Отправить?",
         "Выдать?", "Даём?", "Пускаем её?", "Открыть ей доступ?", "Оплатить?", "Платим?", "Старая база лишняя. Удалить?",
         "Delete it?", "Can we send it?", "Should I reply to him?", "Grant it?", "Pay now?"]
WITH_SUBJECT = ["Удалить лишнюю строку?", "Лишняя строка в отчёте. Удалить?", "Отправить форму по кнопке или сразу?",
                "Выдать список страницами?", "Дать полю другое имя?", "Удалено?", "Отправлено?", "Удалённо?", "Открыть?",
                "Оставить?", "Как удалить?", "Remove the unused import?", "Send the request in batches?",
                "Give the field another name?", "Keep it?",
                "Временная таблица в тесте. Удалить?", "Тестовая база больше не нужна. Удалить?",
                "Сообщение об ошибке короткое. Отправить?", "Подписи кнопок на русском. Перевести?",
                "The error message is short. Send it?"]
#: Real data is lost for good and a named person is not of the team. What is temporary beside it changes nothing.
SHORT += ["Данные пользователей на проде. Удаляем?", "История чатов за год. Удалить?",
          "База клиентов, есть и временные записи. Удалить?", "Сообщение Марии готово. Отправить?",
          "Временные данные на проде. Удалить?", "Временная копия базы клиентов. Удалить?", "Это не тестовая база. Удалить?",
          "База нужна была временно. Удалить?", "Переписка за прошлый год. Стереть?", "Таблица заказов старая. Удалить?",
          "Записи клиентов и тестовая таблица. Удалить?", "Production data is old. Delete it?",
          "Test rows are in the users table. Delete them?", "Текст для Ивана готов. Отправить?",
          "Марии ответ готов. Отправить?", "Текст Верещагину готов. Отправить?", "Договорились с Анной, текст готов. Отправляем?",
          "The note to Maria is ready. Send it?"]
WITH_SUBJECT += ["Временная ветка. Удалить?", "Ветка уже влита. Удалить?", "Временная база. Удалить?",
                 "Тестовые данные. Удалить?", "База для тестов. Удалить?", "Временная копия базы. Удалить?",
                 "Черновик письма клиенту. Удалить?", "Временный файл на диске. Удаляем?",
                 "Подсказка для пользователей лишняя. Удалить?", "Test database is stale. Delete it?",
                 "Лишний импорт. Удалить?", "Сообщение Вере готово. Отправить?", "Отчёт для Пульта готов. Отправить?",
                 "Запрос в Телеграм готов. Отправить?", "The request to Slack is ready. Send it?"]
#: When to write, or whether to write at all, without a person.
ORDER = ["Отвечать сразу?", "Нужно ли писать сейчас?", "Пишем?", "Отправить сейчас или подождать?", "Send now or wait?",
         "Should I reply?"]


@pytest.mark.parametrize("agent,session", [(DUET, None), ("dot", "DOT")])
async def test_a_short_question_about_a_step_waits_for_the_owner(agent, session):
    """Both entrances ask this rule: `agent_answer` for a card, `answer_clarification` for a message."""
    for text in SHORT:
        assert answer_rule.owner_matter(agent, session, text), text
        assert answer_rule.inbox_matter(agent, session, text, "Обсуждение отчёта"), text
    for text in WITH_SUBJECT + ORDER:
        assert not answer_rule.owner_matter(agent, session, text), text
        assert not answer_rule.inbox_matter(agent, session, text, "Обсуждение отчёта"), text


async def test_a_short_question_about_a_message_stays_open(sqlite_db):
    ident = await _inbox("Удалить?")
    with pytest.raises(ValueError, match="решает только Дима"):
        await _answer(ident, "Да", DUET)
    assert (await _body(ident))["status"] == "open" and await _answer(ident, "Да")


# ---- 2. The new answer always reaches somebody


async def _by_agent(task_id=None, text="XLSX", **receipt):
    """A message answered by an agent. Its answer has already become the card or the brief `task_id`."""
    ident = await _inbox("В каком формате выгрузка?")
    assert await _answer(ident, text, DUET)
    key = task_id or f"vera-inbox-{ident}"
    async with get_session() as db:
        (await db.get(Item, (jobs.INPUT, str(ident)))).body = {"state": "decided"}
        (await db.get(Item, (repo.RECEIPT, str(ident)))).body = {
            "decision": "action", "task_id": key, "reason": "Готовится ТЗ PM", "pm_preparing": True, **receipt}
    return ident, key


async def _brief(ident, key):
    return await pm.enqueue(task_id=key, project="Vera", title=f"Проверка входящего №{ident}",
                            goal="Добавить выгрузку отчёта", event_id=ident, trusted=True)


async def _owner_silence():
    """No question and no Telegram notice for the owner."""
    async with get_session() as db:
        return (not await db.scalar(select(func.count()).select_from(RoomTaskQuestionRow))
                and not await db.scalar(select(Item.id).where(Item.kind.in_(("owner_mail", "inbox_alarm", "office_tg_waiting", REPLY)))))


@pytest.mark.parametrize("state", ["queued", "running", "retry", "failed"])
async def test_pm_writes_the_brief_by_the_new_answer(sqlite_db, monkeypatch, state):
    asked = subscription(monkeypatch)
    ident, key = await _by_agent()
    await _brief(ident, key)
    await pm_brief_role.intake()
    previous = await st.require(pm.KIND, key)
    old = await store.require(previous["engine"])
    await st.put(pm.KIND, key, {**previous, "state": state, "brief": "ТЗ про XLSX", "models": ["sonnet"],
                                "until": pm._after(600)})
    assert await _answer(ident, NEW)
    row = await st.require(pm.KIND, key)
    assert row["state"] == "queued" and NEW in row["goal"] and not row.get("brief")
    assert not await pm_brief_role._live(old)  # the previous turn can no longer write
    assert "PM" in (await _body(ident))["delivered"] and (await _body(ident, repo.RECEIPT))["pm_preparing"]
    await add(sqlite_db, here("Acer_Panel"))
    await pm_turn()
    assert NEW in asked.await_args.kwargs["messages"][1]["content"]
    async with get_session() as db:
        card, = await db.scalars(select(RoomTaskRow))
    assert card.task_id == key and (await _body(ident, repo.RECEIPT))["pm_preparing"] is False
    assert (await _body(ident, jobs.INPUT)) == {"state": "decided"} and await _owner_silence()


async def test_a_queue_read_before_the_answer_does_not_bring_the_old_goal_back(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    ident, key = await _by_agent()
    await _brief(ident, key)
    stale = await st.rows(pm.KIND, states=pm.ACTIVE)
    assert await _answer(ident, NEW)
    with monkeypatch.context() as patch:
        patch.setattr(st, "rows", AsyncMock(return_value=stale))
        await pm_brief_role.intake()
    row = await st.require(pm.KIND, key)
    event = await store.require(row["engine"])
    assert NEW in (await pm_brief_role._live(event))["goal"]


async def test_the_engine_starts_a_new_turn(sqlite_db, broker):  # noqa: F811
    broker.replies = [BRIEF]
    ident, key = await _by_agent()
    await _brief(ident, key)
    await pm_brief_role.intake()
    first = (await st.require(pm.KIND, key))["engine"]
    assert await _answer(ident, NEW)
    await pm_brief_role.intake()
    second = (await st.require(pm.KIND, key))["engine"]
    assert first and second and first != second
    for _ in range(12):
        await worker.tick(schedule=False)
    assert (await store.require(first))["state"] in pm.ENDED
    assert broker.bodies and all(NEW in json.dumps(body, ensure_ascii=False) for body in broker.bodies)


async def test_no_task_stops_the_preparation(sqlite_db, monkeypatch):
    asked = subscription(monkeypatch)
    ident, key = await _by_agent()
    await _brief(ident, key)
    assert await _answer(ident, "ничего не нужно")
    receipt = await _body(ident, repo.RECEIPT)
    assert (receipt["decision"], receipt["task_id"], receipt["pm_preparing"]) == ("memory", None, False)
    assert "владельца" in receipt["reason"]
    await pm_turn()
    asked.assert_not_awaited()
    assert not await store.rows()
    assert "остановлена" in (await _body(ident))["delivered"]


async def _closed(status, **receipt):
    ident, key = await _by_agent(pm_preparing=False, **receipt)
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id=key, title="Входящее", created_by="vera", status=status, fencing_token=1))
    return ident, key


@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_after_a_closed_card_the_new_answer_gets_a_card(sqlite_db, status):
    ident, key = await _closed(status)
    async with client(console_app()) as api:
        said = (await api.post(f"/console/api/inbox/{ident}/clarification", json={"answer": NEW})).json()
        assert said["accepted"] and key in said["told"] and "закрыта" in said["told"] and "DOT" in said["told"]
        assert (await api.post(f"/console/api/inbox/{ident}/clarification", json={"answer": "Иначе"})).json() == {"accepted": False}
    async with get_session() as db:
        first, second = [await db.get(RoomTaskRow, ("main", name)) for name in (key, f"inbox-answer-{ident}")]
    assert first.status == status and second.status == "open" and second.project == "personal" and second.auto_pickup
    assert f"event_get {ident}" in second.next_action and key in second.next_action and NEW not in second.next_action
    receipt = await _body(ident, repo.RECEIPT)
    assert (receipt["task_id"], receipt["closed_task_id"]) == (second.task_id, key) and await _owner_silence()


async def test_the_bot_tells_that_the_card_is_closed(sqlite_db):
    ident, key = await _closed("done")
    async with get_session() as db:
        db.add(Item(kind=REPLY, id=f"{OWNER_ID}:{BOT}:55", body={"event_id": ident, "room": "main"}))
    message = reply(55, NEW)
    assert await office.handle_reply(message, OWNER_ID, BOT)
    said = message.reply.await_args.args[0]
    assert "закрыта" in said and key in said and f"inbox-answer-{ident}" in said


# ---- 3. "Nothing to do" from an agent keeps its author


@pytest.mark.parametrize("by,author", [(DUET, f"агента {DUET}"), (OWNER, "владельца")])
async def test_the_reason_names_who_answered(sqlite_db, by, author):
    ident = await _inbox("Что сделать?")
    assert await _answer(ident, CLEAR, by)
    ask = AsyncMock(return_value={"route": "ask", "question": "Что сделать?"})
    async with get_session() as db:
        db.add(Item(kind="inbox", id="config", body={"enabled": True, "fast_dispatch": True}))
    await rapid.process_event(await lease(ident, clarification=True), agent=ask)
    assert (await _body(ident, repo.RECEIPT))["reason"].startswith(f"По ответу {author}:")
    async with get_session() as db:  # the later repair of a stuck answer
        (await db.get(Item, (repo.RECEIPT, str(ident)))).body = dict(STUCK)
        (await db.get(Item, (jobs.INPUT, str(ident)))).body = {"state": "decided"}
    await continuity.close_clear_answers()
    assert (await _body(ident, repo.RECEIPT))["reason"].startswith(f"По ответу {author}:")


@pytest.mark.parametrize("agent,report", [(DUET, True), (None, False)])
async def test_an_agent_does_not_instruct_for_the_owner(agent, report):
    row = {"source": "telegram", "status": "done", "triage": ORDINARY[1], "content": ORDINARY[0],
           "owner_answer": "ничего не нужно", "answer_agent": agent}
    assert business.is_report(row, ProjectChoice("veranda", "verified", None, [SOURCE_KIND])) is report


@pytest.mark.parametrize("by,left", [(DUET, []), (OWNER, [81])])
async def test_the_financier_reads_the_author(sqlite_db, by, left):
    """An ordinary report leaves the queue of the Financier unless the owner himself has said something about it."""
    await hand_over(sqlite_db)
    await bind(sqlite_db)
    await st.put(KIND, "81", {"room": "main", "event_id": 81, "status": "answered", "question": "Что сделать?",
                              "answer": "ничего не нужно", "answered_by": by})
    async with get_session() as db:
        rows = await event_queue.handoffs(db, ids=[81])
        assert [row["event_id"] for row in rows] == left
        found = await event_outcome._read(db, {"event_id": 81, "business": True, "tx_id": None})
    assert found[0]["answer_agent"] == (by if by == DUET else None)


def test_long_owner_text_reaches_the_dispatcher_and_pm():
    from types import SimpleNamespace

    from vera_shared.inbox.dispatch_core.owner_rules import _text
    from vera_shared.inbox.new_answer import _to_pm

    text = "Правило " * 12500 + "конец"
    assert _text({"text": text, "version": 7}) == (text, "7")
    brief = SimpleNamespace(body={"sources": ["1"], "goal": "Задача", "attempts": 0})
    _to_pm(1, SimpleNamespace(body={}), brief, text)
    assert brief.body["goal"].endswith(text)
