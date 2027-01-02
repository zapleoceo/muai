"""PM as a role, end to end: real cards, transactions and engine. Only the Broker with its model is a stand-in."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import (
    office_pm,
    pm_brief,
    pm_brief_role,
    pm_questions,
    pm_role,
    pm_server_role,
    stuck_view,
    studio_broker,
    studio_tasks,
)
from dashboard.console.department import api as department_api
from dashboard.console.department import role_worker, roles, sending, store, worker
from dashboard.console.studio_team import state as st
from office_pm_helpers import quota
from sqlalchemy import func, or_, select
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_pm_complexity import SONNET, _profile
from vera_mcp.room_redact import task_view
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.delivery import selection
from vera_shared.llm.agent_registry import TEMPLATES
from vera_shared.office import (
    agent_answer,
    full_brief,
    pm_engine,
    question_route,
)
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_estimates import (
    MISSING_ESTIMATE,
    PREPARATION,
    shown_estimate,
)
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.office.request_terms import OWNER_WAITS
from vera_shared.room import messages, questions, queue_list, task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner, resume_by_owner
from vera_shared.room.privacy import reading_as
from vera_shared.room.task_cancel import cancel
from vera_shared.room.task_card import read_card
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ENDED = ("done", "failed", "cancelled")
BRIEF = json.dumps({**dict.fromkeys(pm_brief.FIELDS, "Проверить пульт"), "complexity": "standard", "model": "sonnet",
                    "qa_required": True, "decision_reason": "Обычная доработка",
                    "work_estimate": {"hours": 2.5, "reason": "Доработка формы и проверка её поведения"}})
RULES = "Справка PM: Берите ДД.ММ"
WORK = json.dumps({"kind": "fact", "fact": next(iter(pm_role.facts_of(RULES)))})


@pytest.fixture(autouse=True)
def _own_words(monkeypatch):
    """The text that PM writes for the owner is checked in test_pm_owner_text."""
    monkeypatch.setattr(bot.owner_text, "pm_writes", lambda *_: False)


class Broker:
    """One job per key. The last reply repeats; a reply is a text, a failed status or an error of the POST."""

    def __init__(self):
        self.replies, self.bodies, self.jobs, self.keys = [WORK], [], {}, {}

    async def request(self, path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True, "no_paid": True}
        if path != "jobs":
            return self.jobs[int(path.split("/")[1])]
        assert params == {"queue": "agent.office.pm"}
        if key not in self.keys:
            reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
            self.bodies.append(post)
            if isinstance(reply, Exception):
                raise reply
            number = self.keys[key] = len(self.keys) + 1
            self.jobs[number] = {"job_id": number, "labels": post["labels"], "trace_id": post["trace_id"],
                                 **(reply if isinstance(reply, dict) else {"status": "done", "text": reply})}
        return {"job_id": self.keys[key]}


@pytest.fixture
def broker(monkeypatch, sqlite_db):
    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(pm_server_role.ROLE)
    monkeypatch.setattr(office_pm, "_policy", AsyncMock(return_value=SimpleNamespace(
        allowed=True, prompt="Правила проекта", project_rules=RULES, receipt={"version": 1})))
    fake = Broker()
    monkeypatch.setattr(studio_broker, "request", fake.request)
    return fake


async def drive(limit=60):
    """Tick the real engine until the only event ends. Pauses are skipped."""
    for _ in range(limit):
        await worker.tick(schedule=False)
        row, = await store.rows()
        if row["state"] in ENDED:
            await worker.tick(schedule=False)  # the next intake sees the end
            return row
        if row.get("due"):
            await store.save({**row, "due": None})
    raise AssertionError("the role does not finish")


async def ask(text="Какой формат даты взять в отчёте?"):
    claim = await tasks.claim(room="main", task_id="t", agent="claude", title="Отчёт", lease_seconds=600)
    asked = await questions.ask(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"],
                                question=text)
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).project = "muai"
    return asked["qid"]


async def answers():
    async with get_session() as db:
        return [(a.answered_by, a.text) for a in await db.scalars(select(RoomTaskAnswerRow))]


async def order(key="c", title="Пульт", trusted=True, project="muai"):
    async with st.atomic():
        await office_pm.enqueue(task_id=key, project=project, title=title, goal=f"Добавить поле в {title}", trusted=trusted)
        await st.put(repo.RECEIPT, key, {"task_id": key, "pm_preparing": True})


async def shown():
    return [(i["task_id"], i["status"], i["reason"]) for i in (await studio_tasks.preparations())["items"]]


async def to_owner(qid):
    """The bot sends the question to the owner on its next pass."""
    assert (await st.require(pm_engine.MARK, str(qid)))["state"] == "owner"
    return await bot.send_next(AsyncMock(return_value=5), 7, 8)


async def to_owner_when_confirmed(qid):
    """Time alone does not bring the question to the owner. The word of DOT does, once."""
    send = AsyncMock(return_value=5)
    assert (await st.require(pm_engine.MARK, str(qid)))["state"] == "private"
    now = bot.utc_naive_now
    with patch.object(bot, "utc_naive_now", lambda: now() + 9 * pm_engine.PRIVATE_WINDOW):
        assert not await bot.send_next(send, 7, 8) and not await bot.send_next(send, 7, 8)
    await messages.post_message(room="main", message_id="c", from_agent="dot", task_id="t", status="blocked",
                                from_session="DOT", in_reply_to=pm_engine.request_id(qid, "dot"), body="Выбрать может только он")
    assert await bot.send_next(send, 7, 8) and not await bot.send_next(send, 7, 8)
    return "Выбрать может только он" in send.await_args.args[1]


async def test_pm_sends_a_fact_and_duet_and_dot_get_the_question(broker):
    qid = await ask()
    event = await drive()
    assert event["state"] == "done" and await answers() == []
    body, = broker.bodies
    system = body["messages"][0]["content"]
    assert system.count(TEMPLATES["pm"]) == 1 and "Правила проекта" in system
    assert await to_owner_when_confirmed(qid)
    async with get_session() as db:
        receipt = await db.scalar(select(UsageLogRow).where(UsageLogRow.workflow == "office.pm"))
    assert (receipt.meter["room"], receipt.meter["task"]) == ("main", "t")


@pytest.mark.parametrize("text,fields", [
    ("Проверка прошла. Закрываем карточку или доделываем настройку?", {}),
    ("Нет доступа к нужной системе. Кто может взять работу?", {"personal": True})])
async def test_dot_settles_a_question_without_the_owner(broker, text, fields):
    claim = await tasks.claim(room="main", task_id="t", agent="claude-duet", title="Отчёт", lease_seconds=3600)
    held = {"room": "main", "task_id": "t", "agent": "claude-duet", "fencing_token": claim["fencing_token"]}
    qid = (await questions.ask(**held, question=text))["qid"]
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        for key, value in ({"project": "muai"} | fields).items():
            setattr(row, key, value)
    assert (await questions.ask(**held, question=text))["qid"] == qid  # a repeat is the same question
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    async with get_session() as db:
        sent = [m.to_agent for m in await db.scalars(select(RoomMessageRow)) if m.from_agent == "pm"]
    assert sent == ["dot"] and broker.bodies == []  # the author is not asked to answer itself
    send = AsyncMock(return_value=5)
    assert not await bot.send_next(send, 7, 8)
    # DOT answers in the card, the author withdraws the question and works on under the same lease.
    await questions.withdraw(**held, qid=qid)
    now = bot.utc_naive_now
    with patch.object(bot, "utc_naive_now", lambda: now() + 2 * pm_engine.PRIVATE_WINDOW):
        assert not await bot.send_next(send, 7, 8)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        assert (row.status, row.lease_holder, row.owner) == ("in_progress", "claude-duet", None)
    assert await answers() == [] and not send.await_count


async def test_access_still_needs_the_owner(broker):
    qid = await ask("Выдать доступ к серверу?")
    await worker.tick(schedule=False)
    with pytest.raises(questions.QuestionState):
        await agent_answer.submit("main", "t", qid, "Да", "dot")
    assert await answers() == [] and await to_owner(qid)


async def test_one_of_two_questions_does_not_free_the_card(broker):
    qid = await ask("Закрываем первую часть?")
    async with get_session() as db:
        token = (await db.get(RoomTaskRow, ("main", "t"))).fencing_token
    held = {"room": "main", "task_id": "t", "agent": "claude", "fencing_token": token}
    second = (await questions.ask(**held, question="Выдать доступ к серверу?"))["qid"]
    await worker.tick(schedule=False)
    await questions.withdraw(**held, qid=qid)
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "t"))).status == "blocked"
    assert await to_owner(second)


@pytest.mark.parametrize("reply,reason", [
    (json.dumps({"kind": "owner", "basis": "выбор цели"}), "выбор цели"), ("не JSON", "не разобран"),
    ({"status": "error", "error_code": "cli_error"}, "cli_error")])
async def test_a_question_pm_cannot_answer_is_passed_on(broker, reply, reason):
    broker.replies = [reply]
    qid = await ask()
    event = await drive()
    assert event["state"] == "failed" and reason in event["error"] and len(broker.bodies) == 1
    assert not await answers()
    assert await to_owner_when_confirmed(qid)


async def test_a_question_does_not_wait_for_the_quota(broker):
    broker.replies = [{"status": "error", "error_code": "quota_exhausted", "retry_at": None}]
    qid = await ask()
    row = await drive()
    assert row["state"] == "failed" and "quota_exhausted" in row["error"]
    assert len(broker.bodies) == 1 and not await answers()
    assert await to_owner_when_confirmed(qid)


SPENT = {"status": "error", "error_code": "quota_exhausted", "retry_at": "2099-01-01T00:00:00+00:00"}
WAITS = "Ждёт лимита подписки до 01.01"


async def quota_wait(broker, *later):
    """The brief `c` waits for the quota, `later` are the next answers of the Broker."""
    broker.replies = [SPENT, *later]
    await order(trusted=False)
    for _ in range(3):
        await worker.tick(schedule=False)
    event, = await store.rows()
    assert event["state"] == "queued" and WAITS in (await brief_doc())["reason"] and WAITS in await receipt_reason()
    return event


async def receipt_reason():
    return (await st.require(repo.RECEIPT, "c"))["reason"]


async def test_a_brief_stopped_during_the_wait_does_not_hold_the_others(broker):
    event = await quota_wait(broker, BRIEF)
    await order("d", "Отчёт")
    await department_api.stop_event(event["id"])
    for _ in range(6):
        await worker.tick(schedule=False)
    first, second = await brief_doc(), await st.require(office_pm.KIND, "d")
    assert (first["state"], second["state"]) == (office_pm.CLOSED, "ready")  # a decision of the owner, not a failure
    assert "Остановлено владельцем" in first["reason"] and "Остановлено владельцем" in await receipt_reason()
    assert await shown() == [] and not await _help_cards()
    assert len(broker.bodies) == 2 and len(await store.rows()) == 2  # one turn each, `c` is not asked again


async def test_an_error_of_one_brief_does_not_hold_the_next(broker, monkeypatch):
    event = await quota_wait(broker)
    await order("d", "Отчёт")
    follow = pm_brief_role._follow

    async def broken(row):
        if row["id"] == "c":
            raise KeyError("error")
        await follow(row)
    monkeypatch.setattr(pm_brief_role, "_follow", broken)
    await pm_brief_role.intake()
    assert (await st.require(office_pm.KIND, "d"))["engine"] not in (None, event["id"])


async def test_an_ordinary_failure_after_the_wait_replaces_its_reason(broker):
    event = await quota_wait(broker, {"status": "error", "error_code": "cli_error"})
    await store.save({**event, "due": None})
    for _ in range(3):
        await worker.tick(schedule=False)
    assert "cli_error" in (await brief_doc())["reason"] and "cli_error" in await receipt_reason()


@pytest.mark.parametrize("mode", ["off", "drain"])
async def test_a_waiting_brief_resumes_when_pm_takes_new_work(broker, monkeypatch, mode):
    first = await quota_wait(broker, BRIEF)
    monkeypatch.setenv("PM_ENGINE", mode)
    for _ in range(3):
        await worker.tick(schedule=False)
    waiting = await brief_doc()
    assert waiting["state"] == ("retry" if mode == "drain" else "queued") and len(broker.bodies) == 1
    if mode == "drain":
        assert waiting["engine"] is None and (await store.rows())[0]["state"] == "done"
    else:
        assert waiting["engine"] == first["id"]

    monkeypatch.setenv("PM_ENGINE", "on")
    for _ in range(8):
        for event in await store.rows():
            if event.get("due"):
                await store.save({**event, "due": None})
        await worker.tick(schedule=False)
        if (await brief_doc())["state"] == "ready":
            break
    assert (await brief_doc())["state"] == "ready" and len(broker.bodies) == 2


async def test_a_hint_that_cannot_be_written_does_not_hide_the_question(broker, monkeypatch):
    monkeypatch.setattr(pm_questions, "_hint", AsyncMock(side_effect=RuntimeError))
    qid = await ask()
    event = await drive()
    assert event["state"] == "failed" and event["failures"] == 3 and len(broker.bodies) == 1
    assert await to_owner_when_confirmed(qid)


async def test_a_request_the_broker_refuses_does_not_hide_the_question(broker, monkeypatch):
    broker.replies = [studio_broker.BrokerError(422, "Плохой запрос", status=422)]
    qid = await ask()
    assert (await drive())["state"] == "failed"  # the engine ended it without the role
    now = bot.utc_naive_now
    monkeypatch.setattr(bot, "utc_naive_now", lambda: now() + pm_engine.WINDOW)
    assert (await st.require(pm_engine.MARK, str(qid)))["state"] == "pm" and not await answers()
    assert not await bot.send_next(AsyncMock(return_value=5), 7, 8)
    assert await to_owner_when_confirmed(qid)


async def test_a_brief_opens_the_card(broker):
    broker.replies = ["{}", BRIEF]
    await order()
    event = await drive()
    assert event["state"] == "done" and len(broker.bodies) == 2 and await shown() == []
    async with get_session() as db:
        card = await db.scalar(select(RoomTaskRow))
    assert (card.task_id, card.responsible, card.auto_pickup) == ("c", SERVER_DISPATCHER, True)
    assert "Проверить пульт" in card.next_action


@pytest.mark.parametrize("bad,told", [
    ("Не JSON", "ТЗ не принято"), (json.dumps({**json.loads(BRIEF), "Цель": "", "Нужно": ""}), "не заполнены поля: Цель, Нужно")])
async def test_a_refused_brief_tells_the_model_what_to_fix(broker, bad, told):
    broker.replies = [bad, BRIEF]
    await order()
    assert (await drive())["state"] == "done"
    first, second = (body["messages"][0]["content"] for body in broker.bodies)
    assert told not in first and second.startswith(first) and told in second
    asked, again = (json.loads(body["messages"][1]["content"]) for body in broker.bodies)
    assert "previous_answer" not in asked and again == {**asked, "previous_answer": bad}  # it corrects its own draft


async def test_empty_brief_rebuilt_without_a_draft(broker):
    broker.replies = ["{}", "{}", BRIEF]
    await order(trusted=False)
    assert (await drive())["state"] == "done"
    assert [json.loads(body["messages"][1]["content"]).get("previous_answer")
            for body in broker.bodies] == [None, "{}", None]
    async with get_session() as db:
        card, = await db.scalars(select(RoomTaskRow))
        assert "Проверить пульт" in card.next_action


@pytest.mark.parametrize("other", ["не JSON", '{"Цель": "Проверить пульт"}', '{"Нужно": "abc"}'])
async def test_ordinary_refusal_breaks_empty_streak(broker, other):
    broker.replies = ["{}", "{}", other, "{}", "{}", BRIEF]
    await order(trusted=False)
    assert (await drive())["state"] == "done"
    assert len(broker.bodies) == 6


async def test_empty_brief_stays_visible_until_explicit_retry(broker):
    broker.replies = ["{}"]
    await order(trusted=False)
    assert (await drive())["state"] == "failed"
    stopped = await brief_doc()
    assert stopped["notification_only"] and stopped["help_card"] is None
    # The previous release recorded the terminal engine outcome without either marker.
    await st.put(office_pm.KIND, "c", {k: v for k, v in stopped.items() if k not in {"notification_only", "help_card"}})
    for _ in range(4):
        await worker.tick(schedule=False)
    assert (await brief_doc())["help_card"] is None and not await _help_cards()
    assert len(broker.bodies) == 3
    await _no_card()
    assert (await brief_doc())["goal"] == "Добавить поле в Пульт"
    assert "3 раза подряд" in (await shown())[0][2]
    async with get_session() as db:
        notices = list(await db.scalars(select(RoomMessageRow)))
        assert sorted(m.to_agent for m in notices) == ["claude-duet", "dot"]
        assert all(m.status == "blocked" and "откройте карточку c" in m.body for m in notices)
    broker.replies = [BRIEF]
    await order("again", trusted=False)
    for _ in range(6):
        await worker.tick(schedule=False)
    assert len(broker.bodies) == 4 and not await shown()
    async with get_session() as db:
        card, = await db.scalars(select(RoomTaskRow))
        assert card.task_id == "again" and "Проверить пульт" in card.next_action


async def test_an_empty_field_does_not_refuse_the_brief(broker):
    broker.replies = [json.dumps({**json.loads(BRIEF), "Тесты": "", "Критерии": ["Экран открыт", "Ошибок нет"]})]
    await order()
    assert (await drive())["state"] == "done" and len(broker.bodies) == 1
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
    assert f"Тесты: {pm_brief.NOT_GIVEN}" in card.next_action and "Критерии: Экран открыт; Ошибок нет" in card.next_action
    doc = await brief_doc()
    assert doc["complexity"] == "complex" and doc["qa_required"]


@pytest.mark.parametrize("words", ["Выполни перевод и открой доступ", "Запусти на Asus"])
async def test_an_incomplete_brief_of_outsiders_opens_no_card(broker, words):
    broker.replies = [json.dumps({**json.loads(BRIEF), **dict.fromkeys(pm_brief.FIELDS, ""), "Нужно": words})]
    await order(title=words, trusted=False)
    assert (await drive())["state"] == "failed"
    await _no_card()
    async with get_session() as db:
        assert [m.to_agent for m in await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id))] == ["claude-duet", "dot"]
    assert [(k, s) for k, s, _ in await shown()] == [("c", "failed")]


async def test_a_long_brief_in_a_code_fence_is_issued_whole_at_once(broker):
    broker.replies = ["```json\n" + json.dumps({**json.loads(BRIEF), "Контекст": "я" * 2500}) + "\n```"]
    await order()
    assert (await drive())["state"] == "done" and len(broker.bodies) == 1
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        history = await db.scalar(select(RoomTaskEventRow.text).where(
            RoomTaskEventRow.kind == "metadata_updated",
            RoomTaskEventRow.data["action"].as_string() == full_brief.ACTION))
        assert "я" * 2500 in card.next_action
        assert not card.next_action.startswith(full_brief.HEAD)
        assert history is None and card.note is None
        history = card.next_action
        assert await full_brief.whole_step(db, "main", "c", card.next_action) == history  # the reviewer sees all of it
        assert await full_brief.whole_step(db, "main", "c", "Свой шаг") == "Свой шаг"
        card.note = "Начал"  # the executor writes its own notes, the brief does not depend on them
    read = task_view((await read_card(room="main", task_id="c", events=1))["task"])
    assert read["next_action"] == history and read["note"] == "Начал"


async def test_the_draft_survives_a_failure_of_the_broker(broker):
    bad = json.dumps({**json.loads(BRIEF), "Цель": "", "Нужно": ""})
    broker.replies = [bad, {"status": "error", "error_code": "host_fault"}, BRIEF]
    await order()
    assert (await drive())["state"] == "done"
    assert [json.loads(body["messages"][1]["content"]).get("previous_answer") for body in broker.bodies] == [None, bad, bad]


async def test_access_after_the_beginning_of_a_brief_is_still_a_matter_of_the_owner(broker):
    text = "Показать поле. " * 200 + "Выдать доступ подрядчику."
    qid = await ask("Какой вариант взять, А или Б?")
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "t"))
        task.next_action = full_brief.legacy_card_step(text)
        question = await db.get(RoomTaskQuestionRow, qid)
        assert await question_route.first_responder(db, task, question) == pm_engine.WITH_PM
    async with get_session() as db:
        await record_event(db, room="main", task_id="t", kind="metadata_updated", agent=full_brief.WRITER,
                           source_kind="service", text=text, data={"action": full_brief.ACTION})
    async with get_session() as db:
        task, question = await db.get(RoomTaskRow, ("main", "t")), await db.get(RoomTaskQuestionRow, qid)
        assert await question_route.first_responder(db, task, question) == pm_engine.WITH_PRIVATE
    with pytest.raises(questions.QuestionState):
        await agent_answer.submit("main", "t", qid, "А", "dot")


FAULTS = {"answer": "{}", "broker": {"status": "error", "error_code": "host_fault"},
          "refusal": studio_broker.BrokerError(422, "Плохой запрос", status=422)}


@pytest.mark.parametrize("fault,turns", [("answer", 6), ("broker", 3), ("refusal", 1)])
async def test_a_trusted_order_without_a_brief_becomes_one_card(broker, fault, turns):
    broker.replies = [FAULTS[fault]]
    goal = "Добавить поле " + "ю" * 3000
    async with st.atomic():
        await office_pm.enqueue(task_id="c", project="muai", title="Пульт", goal=goal, trusted=True)
        await st.put(repo.RECEIPT, "c", {"task_id": "c", "pm_preparing": True})
    await drive()
    for _ in range(3):
        await worker.tick(schedule=False)
    assert len(broker.bodies) == turns and len(await store.rows()) == 1
    assert await shown() == [("c", "retry", office_pm.MISSING_ESTIMATE)]
    async with get_session() as db:
        card, = await db.scalars(select(RoomTaskRow))
        assert not list(await db.scalars(select(RoomMessageRow)))  # nobody has to repeat the assignment
        assert (await db.scalar(select(func.count()).where(RoomTaskEventRow.kind == "created"))) == 1
        assert goal in await full_brief.whole_step(db, "main", "c", card.next_action)
    assert (card.task_id, card.status, card.auto_pickup) == ("c", "open", False)
    assert pm_brief_role.FAILED in card.next_action and card.waiting_reason == office_pm.MISSING_ESTIMATE
    assert (await brief_doc())["estimate_pending"] and await receipt_reason() == office_pm.MISSING_ESTIMATE


async def _cards():
    """The cards of the assignments themselves: the card «нужна помощь» of a stop is not one of them."""
    async with get_session() as db:
        return [c for c in await db.scalars(select(RoomTaskRow)) if not c.task_id.startswith(office_pm.HELP)]


async def _no_card():
    assert not await _cards()


@pytest.mark.parametrize("fault,turns", [("answer", 6), ("broker", 3), ("refusal", 1)])
async def test_a_failed_order_that_names_a_device_stays_out_of_the_pool(broker, fault, turns):
    broker.replies = [FAULTS[fault]]
    await order(title="Пульт на Acer")
    assert (await drive())["state"] == "failed" and len(broker.bodies) == turns
    await _no_card()
    assert (await brief_doc())["state"] == "failed"
    async with get_session() as db:
        assert [m.to_agent for m in await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id))] == [
            "claude-duet", "dot"]


async def test_six_bad_answers_in_drain_open_no_card(broker, monkeypatch):
    broker.replies = [FAULTS["answer"]]
    await order()
    await worker.tick(schedule=False)
    monkeypatch.setenv("PM_ENGINE", "drain")
    assert (await drive())["state"] == "failed" and len(broker.bodies) == 6
    await _no_card()
    assert (await brief_doc())["state"] == "failed"


@pytest.mark.parametrize("fault", ["broker", "refusal"])
@pytest.mark.parametrize("mode", ["drain", "off"])
async def test_a_refusal_seen_after_the_switch_opens_no_card(broker, monkeypatch, mode, fault):
    broker.replies = [FAULTS[fault]]
    await order()
    while (await store.rows() or [{"state": ""}])[0]["state"] not in ENDED:
        await worker.tick(schedule=False)
        for event in await store.rows():
            await store.save({**event, "due": None})
    assert (await brief_doc())["state"] in office_pm.ACTIVE  # the role has not seen the end yet
    monkeypatch.setenv("PM_ENGINE", mode)
    await pm_brief_role.intake()
    await _no_card()
    assert (await brief_doc())["state"] == "failed"


async def test_six_bad_answers_when_switched_off_open_no_card(broker, monkeypatch):
    broker.replies = [FAULTS["answer"]]
    await order()
    while (await store.rows() or [{}])[0].get("failures", 0) < pm_brief_role.FAILURES:
        await worker.tick(schedule=False)
        for event in await store.rows():
            await store.save({**event, "due": None})
    monkeypatch.setenv("PM_ENGINE", "off")
    for _ in range(3):
        await worker.tick(schedule=False)
    await _no_card()
    event, = await store.rows()
    assert isinstance(await pm_brief_role._stop(event, await brief_doc()), roles.Fail)


async def test_an_order_stopped_by_the_owner_opens_no_card(broker):
    await order()
    await worker.tick(schedule=False)
    event, = await store.rows()
    await store.save({**event, "state": "queued"})
    await department_api.stop_event(event["id"])
    for _ in range(3):
        await worker.tick(schedule=False)
    await _no_card()
    assert (await brief_doc())["state"] == office_pm.CLOSED
    assert await shown() == [] and not await _help_cards()
    async with get_session() as db:
        assert not list(await db.scalars(select(RoomMessageRow)))  # the owner did it himself, nobody is told


async def _help_cards():
    async with get_session() as db:
        return list(await db.scalars(select(RoomTaskRow).where(or_(
            RoomTaskRow.task_id.startswith(office_pm.HELP), RoomTaskRow.task_id.startswith(office_pm.PRIVATE_HELP)))))


async def test_an_exhausted_preparation_gets_an_owner_and_a_next_step(broker):
    """vera-inbox-637958: six refusals, no card, nobody owned the record."""
    broker.replies = ['{"Цель": "Проверить пульт"}']  # partial brief, not the separate empty-answer path
    await order(trusted=False)
    assert (await drive())["state"] == "failed" and len(broker.bodies) == 6
    doc = await brief_doc()
    assert doc["state"] == office_pm.FAILED and doc["help_card"] == "help-c" and doc["owner"] == selection.PM
    card, = await _help_cards()
    assert (card.status, card.responsible, card.project, card.auto_pickup) == ("open", selection.PM, "muai", True)
    assert "поручению c" in card.next_action and "ТЗ не принято" in card.next_action and "note" in card.next_action
    assert "Добавить поле" not in card.next_action and "Пульт" not in card.next_action  # no text of an outsider
    assert [(r["kind"], r["ref"]) for r in card.refs] == [("source", "office_pm:c")]  # the card adds an `excerpt`
    (item,) = (await studio_tasks.preparations())["items"]
    assert (item["help_card"], item["owner"]) == ("help-c", selection.PM) and item["next_step"] == card.next_action


async def test_a_notice_sent_before_does_not_undo_the_help_card_or_hold_the_others(broker, monkeypatch):
    """29.12: one repeated message_id rolled the help card back every 8 seconds, 3404 times."""
    await order(project="personal", trusted=False)
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    doc = await brief_doc()
    async with get_session() as db:
        await db.delete(await db.get(RoomTaskRow, ("main", "pm-help-c")))
        await db.commit()
    old = {k: v for k, v in doc.items() if k not in ("help_card", "owner", "next_step")}
    await st.put(office_pm.KIND, "c", old)
    await st.put(office_pm.KIND, "bad", {**old, "id": "bad"})
    hand_on = office_pm._hand_on

    async def broken(row):
        if row["id"] == "bad":
            raise RuntimeError("one record")
        await hand_on(row)

    monkeypatch.setattr(office_pm, "_hand_on", broken)
    await office_pm.escalate_failed()
    assert (await brief_doc())["help_card"] == "pm-help-c" and len(await _help_cards()) == 1
    assert len(await messages.history(room="main", limit=10)) == 2


async def test_exhausted_estimate_preparation_notifies_on_the_original_card(broker):
    await order(trusted=False)
    async with st.atomic(), st._use() as db:
        live = await brief_doc()
        await office_pm.issue(db, {**live, **pm_brief.brief(live, BRIEF), "work_estimate": None})
    live = await brief_doc()
    assert live["estimate_pending"]
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    await office_pm.escalate_failed()
    doc = await brief_doc()
    assert doc["state"] == office_pm.FAILED and doc["help_card"] is None
    async with get_session() as db:
        card, = await db.scalars(select(RoomTaskRow))
        assert (card.task_id, card.status, card.waiting_reason, card.auto_pickup) == (
            "c", "open", MISSING_ESTIMATE, False)
        assert card.next_action == office_pm.PREPARATION_FAILED
        notices = list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.to_agent)))
    assert [(m.task_id, m.to_agent) for m in notices] == [("c", "claude-duet"), ("c", "dot")]


async def test_private_preparation_help_goes_to_the_common_queue(broker):
    await order(project="personal", trusted=False)
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    doc = await brief_doc()
    card, = await _help_cards()
    assert (card.task_id, card.personal, card.responsible, card.auto_pickup) == ("pm-help-c", True, "Server_Dispatcher", True)
    assert (doc["help_card"], doc["owner"]) == (card.task_id, card.responsible)
    notices = await messages.history(room="main", limit=10)
    assert len(notices) == 2 and all(m["task_id"] == card.task_id for m in notices)
    with reading_as(False):
        assert not await messages.history(room="main", limit=10)


async def test_the_card_of_a_stop_is_counted_and_becomes_stuck(broker):
    broker.replies = ['{"Цель": "Проверить пульт"}']
    await order(trusted=False)
    await drive()
    fresh = (await stuck_view.stuck_view()).areas["all"]
    assert fresh.count == 0 and {g.key: g.count for g in fresh.groups}["fresh"] == 1  # counted at once
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "help-c"))).updated_at = utc_naive_now() - timedelta(hours=3)
    area = (await stuck_view.stuck_view()).areas["all"]
    assert [i.task_id for i in area.items] == ["help-c"] and area.count == 1  # nobody took it for an hour
    assert sum(g.count for g in area.groups) == 1


@pytest.mark.parametrize("decision", ["silent_cancel", "cancel", "done"])
async def test_only_a_documented_help_card_decision_leaves_the_list(broker, decision):
    await order(trusted=False)
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    assert [k for k, _, _ in await shown()] == ["c"]
    card, = await _help_cards()
    if decision == "silent_cancel":
        async with get_session() as db:
            row = await db.get(RoomTaskRow, ("main", "help-c"))
            row.note = "Старая служебная заметка до решения"
            row.status = "cancelled"
        assert [k for k, _, _ in await shown()] == ["c"]
        return
    if decision == "cancel":
        await cancel(room="main", task_id=card.task_id, agent=card.created_by,
                     fencing_token=card.fencing_token, reason="Поручение больше не требуется")
    else:
        claim = await tasks.claim(room="main", task_id=card.task_id, agent=card.responsible,
                                  lease_seconds=600)
        await tasks.release(room="main", task_id=card.task_id, agent=card.responsible,
                            fencing_token=claim["fencing_token"], status="done",
                            owner_result="Создана рабочая карточка по исходному поручению.")
    assert await shown() == []
    await order("again", trusted=False)
    assert [(k, s) for k, s, _ in await shown()] == [("again", "queued")]


async def test_the_help_card_failing_to_open_does_not_lose_the_stop_and_is_retried(broker, monkeypatch):
    await order(trusted=False)
    real = office_pm.open_in_session
    monkeypatch.setattr(office_pm, "open_in_session", AsyncMock(side_effect=RuntimeError))
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    doc = await brief_doc()
    assert doc["state"] == office_pm.FAILED and "help_card" not in doc and not await _help_cards()
    monkeypatch.setattr(office_pm, "open_in_session", real)
    await pm_brief_role.intake()
    assert (await brief_doc())["help_card"] == "help-c" and len(await _help_cards()) == 1
    await pm_brief_role.intake()
    assert len(await _help_cards()) == 1  # once


async def test_old_stopped_records_are_sorted_out_once(broker):
    """The records of 25.12 and of vera-inbox-637958 were stopped before the rule."""
    for key, reason in (("stopped", office_pm.STOPPED), ("refused", "Не удалось 6 раз подряд: ТЗ не принято"),
                        ("by-hand", "Не вышло")):
        await order(key, title=key, trusted=False)
        doc = await st.require(office_pm.KIND, key)
        await st.put(office_pm.KIND, key, dict(doc, state=office_pm.FAILED, reason=reason))
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="by-hand", title="Вручную", created_by="claude", project="muai",
                           next_action="Начать"))
    await pm_brief_role.intake()
    await pm_brief_role.intake()
    states = {k: (await st.require(office_pm.KIND, k)) for k in ("stopped", "refused", "by-hand")}
    assert states["stopped"]["state"] == office_pm.CLOSED and "Остановлено владельцем" in states["stopped"]["reason"]
    assert states["refused"]["state"] == office_pm.FAILED and states["refused"]["help_card"] == "help-refused"
    assert states["by-hand"]["help_card"] is None  # a card of its own already has an owner
    assert [c.task_id for c in await _help_cards()] == ["help-refused"]
    assert [k for k, _, _ in await shown()] == ["refused"]


async def test_a_ci_incident_stop_opens_no_second_card(broker):
    await order(trusted=True)
    doc = await brief_doc()
    await st.put(office_pm.KIND, "c", dict(doc, ci_event_id=1))
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    assert not await _help_cards()  # the incident card exists and has its own owner


@pytest.mark.parametrize("fault", ["answer", "broker"])
async def test_a_failed_brief_does_not_touch_an_existing_card(broker, fault):
    broker.replies = [FAULTS[fault]]
    await order()
    await worker.tick(schedule=False)
    await _own_card("in_progress")
    await drive()
    await _untouched("in_progress")


async def test_an_old_failed_order_is_not_taken_again(broker):
    await order()
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    for _ in range(3):
        await worker.tick(schedule=False)
    await _no_card()
    assert not broker.bodies and not await store.rows() and (await brief_doc())["state"] == "failed"


async def test_a_failed_order_with_a_card_opened_by_hand_is_not_shown(broker):
    await order()
    async with st.atomic():
        await office_pm.give_up("c", "Не вышло")
    assert [(k, s) for k, s, _ in await shown()] == [("c", "failed")]
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="c", title="Пульт", created_by="claude", project="muai", next_action="Начать"))
    assert await shown() == []
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "c"))).status = "cancelled"
    assert await shown() == []
    async with get_session() as db:
        db.add(RoomTaskQuestionRow(room="main", task_id="c", question="Нужно ли это?", asked_by="claude", status="open"))
    assert [k for k, _, _ in await shown()] == ["c"]  # the question has no answer, so the order is not decided


@pytest.mark.parametrize("fault,turns,reason", [
    ("answer", 3, "ТЗ не принято"), ("effect", 1, "Ошибка шага"), ("broker", 3, "host_fault"), ("refusal", 1, "Плохой запрос")])
async def test_a_constant_failure_stops_and_shows_the_reason(broker, monkeypatch, fault, turns, reason):
    broker.replies = [{"answer": "{}", "effect": BRIEF, "broker": {"status": "error", "error_code": "host_fault"},
                       "refusal": studio_broker.BrokerError(422, "Плохой запрос", status=422)}[fault]]
    if fault == "effect":  # a card cannot be opened at all, so an assignment of the owner stops too
        monkeypatch.setattr(office_pm, "issue", AsyncMock(side_effect=RuntimeError))
    await order(trusted=fault == "effect")
    event = await drive()
    assert event["state"] == "failed" and len(broker.bodies) == turns
    (key, status, why), = await shown()
    assert (key, status) == ("c", "failed") and reason in why
    receipt = await st.require(repo.RECEIPT, "c")
    assert not receipt["pm_preparing"] and reason in receipt["reason"]
    for _ in range(2):
        async with st.atomic():
            await office_pm.give_up("c", "Ещё раз")
    async with get_session() as db:
        sent = list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))
    assert [m.to_agent for m in sent] == ["claude-duet", "dot"]
    assert all("ТЗ c " in m.body and "muai" in m.body and reason in m.body for m in sent)
    assert not any("Пульт" in m.body or "Добавить поле" in m.body for m in sent)  # no text of the assignment
    assert all(("нужно повторить" in m.body) == (fault == "effect") for m in sent)
    assert all(("Источник не доверенный" in m.body) == (fault != "effect") for m in sent)
    await order("again", trusted=fault == "effect")  # the owner repeats the assignment
    assert [(k, s) for k, s, _ in await shown()] == [("again", "queued")]


@pytest.mark.parametrize("after", ["", "\n\nПояснение после ответа."])
async def test_a_brief_inside_an_object_of_its_own_is_accepted(broker, after):
    """vera-inbox-635688: all the fields were there, six times, under `tz`."""
    data = json.loads(BRIEF)
    top = {k: data.pop(k) for k in ("complexity", "model", "qa_required", "decision_reason")}
    reply = {**top, "tz": {"title": "Проверка", **data}, "blocker": {"options": ["Закрыть"]}}
    broker.replies = ["```json\n" + json.dumps(reply, ensure_ascii=False) + "\n```" + after]
    await order(trusted=False)
    await drive()
    assert len(broker.bodies) == 1
    async with get_session() as db:
        card, = await db.scalars(select(RoomTaskRow))
    assert OWNER_WAITS in card.next_action and data["Критерии"] in card.next_action


async def test_the_stop_and_its_messages_are_one_transaction(broker, monkeypatch):
    await order()
    monkeypatch.setattr(office_pm, "add_message", AsyncMock(side_effect=RuntimeError))
    with pytest.raises(RuntimeError):
        async with st.atomic():
            await office_pm.give_up("c", "Лимит")
    assert (await shown())[0][1] == "queued"


async def test_a_waiting_brief_shows_what_it_waits_for(broker):
    office_pm._policy.return_value.allowed = False
    await order()
    for _ in range(3):
        await worker.tick(schedule=False)
    assert await shown() == [("c", "queued", "Ожидаются правила проекта и PM")]
    assert (await store.rows())[0]["state"] == "queued" and not broker.bodies
    async with get_session() as db:
        assert await db.get(RoomTaskRow, ("main", "c")) is None


async def test_other_cards_and_excerpts_do_not_reach_the_model(broker):
    async def neighbour(key, title, project, **fields):
        claim = await tasks.claim(room="main", task_id=key, agent="claude", title=title, lease_seconds=600)
        asked = await questions.ask(room="main", task_id=key, agent="claude", fencing_token=claim["fencing_token"],
                                    question="СЕКРЕТ вопроса?")
        await questions.answer(room="main", task_id=key, qid=asked["qid"], text="СЕКРЕТ ответа", by="owner")
        async with get_session() as db:
            card = await db.get(RoomTaskRow, ("main", key))
            for name, value in {"project": project, "next_action": "СЕКРЕТ шага", **fields}.items():
                setattr(card, name, value)

    await neighbour("СЕКРЕТ-1", "Отчёт", "muai", personal=True)
    await neighbour("СЕКРЕТ-2", "Пульт", "muai")
    await neighbour("СЕКРЕТ-3", "Отчёт", "Семья")
    before = await ask("СЕКРЕТ прежнего вопроса?")
    await questions.answer(room="main", task_id="t", qid=before, text="СЕКРЕТ прежнего ответа", by="owner")
    await ask()
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).refs = [
            {"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/530", "excerpt": "СЕКРЕТ выдержки"},
            {"kind": "url", "ref": "https://example.com/СЕКРЕТ"}]
    await drive()
    await order()
    broker.replies = [BRIEF]
    for _ in range(5):
        await worker.tick(schedule=False)
    assert len(broker.bodies) == 2
    sent = json.dumps(broker.bodies, ensure_ascii=False)
    assert "СЕКРЕТ" not in sent and "530" in sent


async def brief_doc():
    return await st.require(office_pm.KIND, "c")


async def test_drain_finishes_the_role_own_brief_after_off(broker, monkeypatch):
    broker.replies = [BRIEF]
    await order()
    await worker.tick(schedule=False)  # the turn is stored and accepted by the Broker
    monkeypatch.setenv("PM_ENGINE", "off")
    await worker.tick(schedule=False)
    assert (await store.rows())[0]["state"] == "running" and await shown() == [("c", "queued", "ТЗ ждёт, пока PM снова будет брать новые поручения")]
    monkeypatch.setenv("PM_ENGINE", "drain")
    assert (await drive())["state"] == "done" and len(broker.bodies) == 1
    async with get_session() as db:
        assert len(list(await db.scalars(select(RoomTaskRow)))) == 1


async def test_a_late_step_writes_nothing_after_the_switch(broker, monkeypatch):
    broker.replies = [BRIEF]
    await order()
    qid = await ask()
    await worker.tick(schedule=False)
    events = {e["kind"]: e for e in await store.rows()}
    late = {kind: await pm_server_role.apply(e, roles.Answer(BRIEF if kind == "brief" else WORK, {}))
            for kind, e in events.items()}
    monkeypatch.setenv("PM_ENGINE", "off")
    for kind, step in late.items():
        with pytest.raises(sending.Superseded):
            await role_worker._finish(events[kind], step)
    assert await answers() == [] and (await brief_doc())["state"] == "queued"
    assert (await st.require(pm_engine.MARK, str(qid)))["state"] == "pm"
    assert {e["state"] for e in await store.rows()} == {"running"}


async def test_drain_takes_nothing_new_and_publishes_one_card_without_an_executor(broker, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "drain")
    qid = await ask()
    await order()
    await worker.tick(schedule=False)
    assert await store.rows() == [] and await to_owner_when_confirmed(qid)
    monkeypatch.setenv("PM_ENGINE", "on")
    broker.replies = [BRIEF]
    monkeypatch.setattr(office_pm, "executor", AsyncMock(return_value=None))
    await worker.tick(schedule=False)
    monkeypatch.setenv("PM_ENGINE", "drain")
    assert (await drive())["state"] == "done"
    doc = await brief_doc()
    assert doc["state"] == "ready" and doc["stage"] == office_pm.CHOOSING and doc["qa_required"]
    assert office_pm.CHOOSING in await receipt_reason()
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, {**doc, "state": "running"})
    monkeypatch.setenv("PM_ENGINE", "off")
    await worker.tick(schedule=False)
    assert len(broker.bodies) == 1
    async with get_session() as db:
        task = (await db.scalars(select(RoomTaskRow).where(RoomTaskRow.task_id == "c"))).one()
        assert task.status == "open" and task.auto_pickup and task.lease_holder is None
        assert task.responsible == PM_WAITING_ASSIGNEE and task.waiting_until is None
        events = await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "c"))
        assert sum((e.data or {}).get("delivery") == "awaiting_executor" for e in events) == 1


@pytest.mark.parametrize("project", ["personal", "family"])
async def test_personal_brief_without_executor_can_be_taken_from_the_queue(broker, project, monkeypatch):
    from vera_shared.room.personal import is_personal
    from vera_shared.room.privacy import reader, reading_as

    broker.replies = [BRIEF]
    monkeypatch.setattr(office_pm, "executor", AsyncMock(return_value=None))
    await order(project=project)
    assert (await drive())["state"] == "done"
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "c"))
        assert is_personal(task) and task.status == "open" and not task.lease_holder
        assert not list(await db.scalars(select(RoomMessageRow)))
    who = await _worker("Free")
    with reading_as(await reader(who["agent"], who["instance"])):
        assert not await queue_list.list_tasks(room="main", status=None, limit=10)
    assert await _next(who) == "c"
    assert await _next(await _worker("DOT")) is None


async def test_a_late_reply_of_the_model_changes_nothing_after_the_handover(broker, monkeypatch):
    qid = await ask()
    await worker.tick(schedule=False)
    monkeypatch.setenv("PM_ENGINE", "off")
    send = AsyncMock(return_value=5)
    assert not await bot.send_next(send, 7, 8)  # the engine has it until its deadline
    now = bot.utc_naive_now
    monkeypatch.setattr(bot, "utc_naive_now", lambda: now() + pm_engine.WINDOW)
    assert not await bot.send_next(send, 7, 8)
    mark = await st.require(pm_engine.MARK, str(qid))
    monkeypatch.setenv("PM_ENGINE", "on")
    assert (await drive())["state"] == "done"
    assert await st.require(pm_engine.MARK, str(qid)) == mark and mark["state"] == "private"
    async with get_session() as db:
        sent = [m.to_agent for m in await db.scalars(select(RoomMessageRow)) if m.from_agent == "pm"]
    assert sent == ["claude-duet", "dot"] and await answers() == [] and not send.await_count


async def test_with_off_the_registered_role_takes_nothing(broker, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid = await ask()
    await order()
    await worker.tick(schedule=False)
    assert await store.rows() == [] and not await st.find(pm_engine.MARK, str(qid))
    assert (await brief_doc())["state"] == "queued" and not broker.bodies
    assert not await bot.send_next(AsyncMock(return_value=5), 7, 8)  # the bot gives the question to Duet and DOT
    assert await to_owner_when_confirmed(qid)


async def test_a_ready_brief_goes_to_a_session_whose_quota_is_low(broker, sqlite_db):
    broker.replies = [BRIEF]
    await add(sqlite_db, here("Acer_Panel"), _profile("Acer_Panel", SONNET), quota("Acer_Panel", used=95))
    await order(project="Vera")
    assert (await drive())["state"] == "done"
    async with sqlite_db() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        assert card.responsible == "Acer_Panel" and card.status == "open"
    assert len(broker.bodies) == 1
    assert (await brief_doc())["state"] == "ready"


async def test_trusted_brief_stays_in_preparation_when_pm_quota_exhausted(broker):
    broker.replies = [SPENT]
    await order()
    for _ in range(6):
        await worker.tick(schedule=False)
    doc = await brief_doc()
    assert (doc["state"], doc["stage"], doc["estimate_pending"]) == ("retry", PREPARATION, True)
    assert doc["qa_required"] and doc["complexity"] == "complex"
    assert len(broker.bodies) == 1
    assert (await store.rows())[0]["state"] == "done"
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "c"))
        assert task.status == "open" and not task.auto_pickup and task.lease_holder is None
        assert "Добавить поле в Пульт" in task.next_action
        assert task.waiting_until is None


async def _worker(session):
    joined = await register_instance(principal="dot", label=session, session=session, client_info={
        "session": session, "executor_model": "gpt-6.3-astra"})
    return {"agent": "dot", "instance": joined["instance"], "session": session, "account": None}


async def _next(who):
    found = await task_queue.next_task(room="main", project=None, lease_seconds=600, **who)
    return found and found["task_id"]


@pytest.mark.parametrize("by_id", [False, True])
@pytest.mark.parametrize("project", ["muai", "Vera", "aibroker", "sniffer", "personal"])
async def test_a_trusted_brief_without_estimate_is_taken_only_by_name(broker, project, by_id):
    broker.replies = [SPENT]
    await order(project=project)
    for _ in range(4):
        await worker.tick(schedule=False)
    assert (await brief_doc())["reason"] == await receipt_reason() == MISSING_ESTIMATE
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        assert (card.responsible, card.auto_pickup, card.status) == (office_pm.PM_WAITING_ASSIGNEE, False, "open")
        assert not list(await db.scalars(select(RoomMessageRow)))  # nobody is told to wait
    who = await _worker("Free")
    if by_id:  # the queue keeps the waiting card, a named claim is not refused for the missing estimate
        held = await tasks.claim(room="main", task_id="c", lease_seconds=600, **who)
        assert held["task_id"] == "c" and held["status"] == "in_progress"
    else:
        assert await _next(who) is None


@pytest.mark.parametrize("preparation_timer", [False, True])
async def test_pm_estimate_releases_the_same_preparation_card_without_a_second_open(broker, preparation_timer):
    await order(trusted=False)
    without = json.dumps({**json.loads(BRIEF), "work_estimate": None})
    async with st.atomic(), st._use() as db:
        live = await brief_doc()
        await office_pm.issue(db, {**live, **pm_brief.brief(live, without)})
    if preparation_timer:
        async with get_session() as db:
            card = await db.get(RoomTaskRow, ("main", "c"))
            card.waiting_until = bot.utc_naive_now() + pm_engine.WINDOW
    found = await read_card(room="main", task_id="c", events=5)
    attention = found["task"]["attention"]
    assert attention["estimate_pending"] and attention["board_stage"] == "new"
    assert attention["board_action"]["role"] == "Подготовка"
    assert attention["board_action"]["actor"] == pm_engine.PM
    who = await _worker("DOT")
    assert await _next(who) is None
    async with st.atomic(), st._use() as db:
        live = await brief_doc()
        await office_pm.issue(db, {**live, **pm_brief.brief(live, BRIEF)})
    assert await _next(who) == "c"
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        assert card.estimate_hours is None  # оценка PM не является подтверждённым остатком исполнителя
        assert card.waiting_until is None
        events = list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "c")))
    assert sum(event.kind == "created" for event in events) == 1
    assert [event.data["pm_work_estimate"]["hours"] for event in events if (event.data or {}).get("pm_work_estimate")] == [2.5]


async def test_pm_retries_a_preparation_card_when_a_valid_estimate_arrives(broker, sqlite_db):
    from dashboard.absent_responsible import replace_absent
    from test_absent_responsible import _register

    await _register(sqlite_db, office_pm.selection.PM)
    broker.replies = [json.dumps({**json.loads(BRIEF), "work_estimate": None}), BRIEF]
    await order(trusted=False)
    assert (await drive())["state"] == "done"
    preparing = await brief_doc()
    assert preparing["estimate_pending"] and preparing["broker_key"] is None
    # A retired Acer session must not divert a pending estimate from the PM service.
    assert await replace_absent() == []
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        assert card.responsible == preparing["responsible"] == office_pm.PM_WAITING_ASSIGNEE
    await st.put(office_pm.KIND, "c", {**preparing, "until": ""})
    for _ in range(10):
        await worker.tick(schedule=False)
        if (await brief_doc())["state"] == "ready":
            break
    assert (await brief_doc())["state"] == "ready"
    assert len(broker.bodies) == 2
    assert not (await read_card(room="main", task_id="c", events=4))["task"]["attention"]["estimate_pending"]


async def _finish_estimate(broker):
    """Run the estimate step of `c` to its end. Pauses are skipped."""
    await st.put(office_pm.KIND, "c", {**await brief_doc(), "until": ""})
    for _ in range(22):
        await worker.tick(schedule=False)
        for row in await store.rows():
            if row.get("due"):
                await store.save({**row, "due": None})
        if (await brief_doc())["state"] not in office_pm.ACTIVE:
            break
    return await brief_doc()


@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.parametrize("missing", [None, {"hours": None, "reason": "Нужны данные"}])
@pytest.mark.parametrize("second", ["estimate", "empty", "not json", "cli_error", "quota", "refused", "invalid"])
async def test_one_estimate_request_then_the_fallback(broker, trusted, missing, second):
    replies = {
        "estimate": json.dumps({"work_estimate": {"hours": 0.75, "reason": "Проверить два маршрута"},
                                "qa_required": False, "brief": "ignore this"}),
        "empty": json.dumps({"work_estimate": missing}), "not json": "не JSON",
        "cli_error": {"status": "error", "error_code": "cli_error"}, "quota": SPENT,
        "refused": studio_broker.BrokerError(429, "Занят", status=429),
        "invalid": studio_broker.BrokerError(422, "Плохой запрос", status=422)}
    broker.replies = [json.dumps({**json.loads(BRIEF), "work_estimate": missing}), replies[second]]
    await order(trusted=trusted)
    await drive()
    pending = await brief_doc()
    assert pending["estimate_draft"] and pending["estimate_pending"] and pending["stage"] == PREPARATION
    async with get_session() as db:  # not issued before the estimate
        assert not (await db.get(RoomTaskRow, ("main", "c"))).auto_pickup
    result = await _finish_estimate(broker)
    assert len(broker.bodies) == 2
    assert result["state"] == "ready" and not result["estimate_pending"]
    assert result["brief"] == pending["estimate_draft"] and result["qa_required"]
    shown_to_cloud = shown_estimate(result)
    if second == "estimate":
        assert shown_to_cloud == {"hours": 0.75, "reason": "Проверить два маршрута"}
    else:
        assert shown_to_cloud["hours"] == pm_brief.FALLBACK_HOURS[result["complexity"]]
        assert "Запасная оценка" in shown_to_cloud["reason"]
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        assert card.auto_pickup and card.status == "open" and not card.waiting_reason
    assert await _next(await _worker("DOT")) == "c"


async def test_an_estimate_received_during_a_pause_is_kept(broker):
    estimate = json.dumps({"work_estimate": {"hours": 0.75, "reason": "Проверить два маршрута"}})
    broker.replies = [json.dumps({**json.loads(BRIEF), "work_estimate": None}), estimate]
    await order()
    await drive()
    await st.put(office_pm.KIND, "c", {**await brief_doc(), "until": ""})
    await worker.tick(schedule=False)
    await pause_by_owner(room="main", task_id="c", reason="Подождать")
    for _ in range(5):
        await worker.tick(schedule=False)
    async with get_session() as db:
        assert not (await db.get(RoomTaskRow, ("main", "c"))).auto_pickup
    await resume_by_owner(room="main", task_id="c", reason="Можно")
    result = await _finish_estimate(broker)
    assert len(broker.bodies) == 2 and result["state"] == "ready" and result["work_estimate"]["hours"] == 0.75


async def test_a_stuck_card_gets_the_fallback_once(broker):
    broker.replies = [BRIEF]
    await order()
    await drive()
    doc = await brief_doc()
    await st.put(office_pm.KIND, "c", {**doc, "work_estimate": None})
    for key, fields in {"taken": {"lease_holder": "dot"}, "held": {"auto_pickup": False}}.items():
        async with get_session() as db:
            db.add(RoomTaskRow(**{"room": "main", "task_id": key, "title": key, "created_by": "office_dashboard",
                                  "status": "open", "auto_pickup": True, **fields}))
        await st.put(office_pm.KIND, key, {**doc, "work_estimate": None})

    async def estimates():
        async with get_session() as db:
            return [e.task_id for e in await db.scalars(select(RoomTaskEventRow).order_by(RoomTaskEventRow.id))
                    if "Запасная оценка" in (e.text or "")]

    for _ in range(2):
        await office_pm.restore_estimates()
    assert shown_estimate(await brief_doc())["hours"] == pm_brief.FALLBACK_HOURS[doc["complexity"]]
    assert await estimates() == ["c"]
    for key in ("taken", "held"):
        assert (await st.require(office_pm.KIND, key))["work_estimate"] is None


@pytest.mark.parametrize("legacy", ["absent", None, {"hours": None, "reason": "нет данных"}])
async def test_old_saved_brief_without_an_estimate_is_not_issued_to_the_queue(broker, legacy):
    await order()
    queued = await brief_doc()
    saved = pm_brief.brief(queued, BRIEF)
    if legacy == "absent":
        del saved["work_estimate"]
    else:
        saved["work_estimate"] = legacy
    policy = await office_pm._policy(queued["project"])
    async with st.atomic():
        await st.put(office_pm.KIND, "c", {
            **queued, **saved, **await office_pm._version(),
            "policy": policy.receipt, "broker_key": "office-pm-v2-saved", "state": "retry", "until": "",
        })
    for _ in range(3):
        await worker.tick(schedule=False)
    assert not broker.bodies
    prepared = await brief_doc()
    assert prepared["stage"] == office_pm.PREPARATION and prepared["estimate_pending"]
    assert prepared["estimate_draft"] == saved["brief"]
    assert prepared["broker_key"] is None  # the next attempt can request the estimate through v3
    who = await _worker("DOT")
    assert await _next(who) is None
    held = await tasks.claim(room="main", task_id="c", lease_seconds=600, **who)
    assert held["task_id"] == "c" and held["status"] == "in_progress"


async def test_complete_reply_without_estimate_does_not_reissue_a_personal_preparation(broker):
    await order()
    without = json.dumps({**json.loads(BRIEF), "work_estimate": None})
    async with st.atomic(), st._use() as db:
        live = await brief_doc()
        await office_pm.issue(db, {**live, **pm_brief.brief(live, without)})
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "c"))
        task.personal = True
    async with st.atomic(), st._use() as db:
        live = await brief_doc()
        await office_pm.issue(db, {**live, **pm_brief.brief(live, without)})
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "c"))
        assert task.personal and not task.auto_pickup
        assert task.waiting_reason == MISSING_ESTIMATE
        assert not list(await db.scalars(select(RoomMessageRow)))


@pytest.mark.parametrize("project", ["muai", "Vera"])
@pytest.mark.parametrize("fields", [{"trusted": False}, {"title": "Пульт на Acer"}])
async def test_a_letter_and_a_named_device_wait_for_the_pm(broker, project, fields):
    broker.replies = [SPENT]
    await order(project=project, **fields)
    for _ in range(4):
        await worker.tick(schedule=False)
    assert (await brief_doc())["state"] == "queued" and WAITS in await receipt_reason()
    async with get_session() as db:
        assert await db.get(RoomTaskRow, ("main", "c")) is None


async def _own_card(status):
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="c", title="Своя", created_by="dima", project="Vera", status=status,
                           responsible="Acer_Vera", next_action="Свой шаг", fencing_token=3))


async def _untouched(status):
    async with get_session() as db:
        card = await db.get(RoomTaskRow, ("main", "c"))
        assert (card.title, card.status, card.responsible, card.next_action, card.fencing_token) == (
            "Своя", status, "Acer_Vera", "Свой шаг", 3)
        assert not [m for m in await db.scalars(select(RoomMessageRow)) if m.message_id.startswith("pm-brief-failed")]
    doc, receipt = await brief_doc(), await st.require(repo.RECEIPT, "c")
    assert (doc["state"], doc["reason"], doc["responsible"]) == ("ready", office_pm.EXISTS, "Acer_Vera")
    assert (receipt["pm_preparing"], receipt["reason"]) == (False, office_pm.EXISTS) and await shown() == []


@pytest.mark.parametrize("status", ["done", "in_progress"])
@pytest.mark.parametrize("when", ["before", "waiting", "stopped"])
async def test_an_existing_card_means_the_brief_is_issued(broker, status, when):
    if when == "before":
        await order()
    else:
        event = await quota_wait(broker, BRIEF)
        if when == "stopped":
            await department_api.stop_event(event["id"])
    await _own_card(status)
    asked = len(broker.bodies)
    for _ in range(3):
        await worker.tick(schedule=False)
        for event in await store.rows():
            await store.save({**event, "due": None})
    await _untouched(status)
    assert len(broker.bodies) == asked and all(e["state"] in ENDED for e in await store.rows())


async def test_a_card_opened_while_the_brief_is_written_is_kept(broker):
    await order()
    await _own_card("in_progress")
    with pytest.raises(RuntimeError):
        async with st.atomic(), st._use() as db:
            await office_pm.issue(db, await brief_doc())
            raise RuntimeError
    assert (await brief_doc())["state"] == "queued" and (await st.require(repo.RECEIPT, "c"))["pm_preparing"]
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, await brief_doc(), unprepared=True)
    await _untouched("in_progress")
