"""PM as a role, end to end: real cards, transactions and engine. Only the Broker with its model is a stand-in."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import (
    office_pm,
    pm_brief,
    pm_server_role,
    studio_broker,
    studio_tasks,
)
from dashboard.console.department import roles, store, worker
from dashboard.console.inbox import repo
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskAnswerRow, RoomTaskRow
from vera_shared.llm.agent_registry import TEMPLATES
from vera_shared.office import pm_engine
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import questions, tasks

pytestmark = pytest.mark.asyncio
ENDED = ("done", "failed", "cancelled")
BRIEF = json.dumps({**dict.fromkeys(pm_brief.FIELDS, "Проверить пульт"), "complexity": "standard", "model": "sonnet",
                    "qa_required": True, "decision_reason": "Обычная доработка"})
WORK = json.dumps({"kind": "work", "answer": "Берите ДД.ММ", "basis": "ТЗ"})


class Broker:
    """One job per key. The last reply repeats; a reply is a text, a failed status or an error of the POST."""

    def __init__(self):
        self.replies, self.bodies, self.jobs, self.keys = [WORK], [], {}, {}

    async def request(self, path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True}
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
        allowed=True, prompt="Правила проекта", receipt={"version": 1})))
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


async def order(key="c"):
    async with st.atomic():
        await office_pm.enqueue(task_id=key, project="muai", title="Пульт", goal="Добавить поле", trusted=True)
        await st.put(repo.RECEIPT, key, {"task_id": key, "pm_preparing": True})


async def shown():
    return [(i["task_id"], i["status"], i["reason"]) for i in (await studio_tasks.preparations())["items"]]


async def to_owner(qid):
    """The bot sends the question to the owner on its next pass."""
    assert (await st.require(pm_engine.MARK, str(qid)))["state"] == "owner"
    return await bot.send_next(AsyncMock(return_value=5), 7, 8)


async def test_pm_answers_a_question(broker):
    await ask()
    event = await drive()
    assert event["state"] == "done" and await answers() == [("pm", "Берите ДД.ММ")]
    body, = broker.bodies
    system = body["messages"][0]["content"]
    assert system.count(TEMPLATES["pm"]) == 1 and "Правила проекта" in system
    assert not await bot.send_next(AsyncMock(), 7, 8)


@pytest.mark.parametrize("reply,reason", [
    (json.dumps({"kind": "owner", "basis": "выбор цели"}), "выбор цели"), ("не JSON", "не разобран"),
    ({"status": "error", "error_code": "quota_exhausted"}, "quota_exhausted")])
async def test_a_question_pm_cannot_answer_goes_to_the_owner(broker, reply, reason):
    broker.replies = [reply]
    qid = await ask()
    event = await drive()
    assert event["state"] == "failed" and reason in event["error"] and len(broker.bodies) == 1
    assert not await answers() and await to_owner(qid)


async def test_an_answer_that_cannot_be_written_goes_to_the_owner(broker, monkeypatch):
    monkeypatch.setattr(questions, "answer", AsyncMock(side_effect=RuntimeError))
    qid = await ask()
    event = await drive()
    assert event["state"] == "failed" and event["failures"] == 3 and len(broker.bodies) == 1
    assert await to_owner(qid)


async def test_a_request_the_broker_refuses_does_not_hide_the_question(broker, monkeypatch):
    broker.replies = [studio_broker.BrokerError(422, "Плохой запрос", status=422)]
    qid = await ask()
    assert (await drive())["state"] == "failed"  # the engine ended it without the role
    now = bot.utc_naive_now
    monkeypatch.setattr(bot, "utc_naive_now", lambda: now() + pm_engine.WINDOW)
    assert (await st.require(pm_engine.MARK, str(qid)))["state"] == "pm" and not await answers()
    assert await bot.send_next(AsyncMock(return_value=5), 7, 8)


async def test_a_brief_opens_the_card(broker):
    broker.replies = ["{}", BRIEF]
    await order()
    event = await drive()
    assert event["state"] == "done" and len(broker.bodies) == 2 and await shown() == []
    async with get_session() as db:
        card = await db.scalar(select(RoomTaskRow))
    assert (card.task_id, card.responsible, card.auto_pickup) == ("c", SERVER_DISPATCHER, True)
    assert "Проверить пульт" in card.next_action


@pytest.mark.parametrize("fault,turns,reason", [
    ("answer", 6, "ТЗ не принято"), ("effect", 1, "Ошибка шага"), ("broker", 3, "host_fault"), ("refusal", 1, "Плохой запрос")])
async def test_a_constant_failure_stops_and_shows_the_reason(broker, monkeypatch, fault, turns, reason):
    broker.replies = [{"answer": "{}", "effect": BRIEF, "broker": {"status": "error", "error_code": "host_fault"},
                       "refusal": studio_broker.BrokerError(422, "Плохой запрос", status=422)}[fault]]
    if fault == "effect":
        monkeypatch.setattr(office_pm, "issue", AsyncMock(side_effect=RuntimeError))
    await order()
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
    await order("again")  # the owner repeats the assignment
    assert [(k, s) for k, s, _ in await shown()] == [("again", "queued")]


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


async def test_with_off_the_registered_role_takes_nothing(broker, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid = await ask()
    await order()
    await worker.tick(schedule=False)
    assert await store.rows() == [] and not await st.find(pm_engine.MARK, str(qid))
    assert (await office_pm._claim())["id"] == "c"
    assert await bot.send_next(AsyncMock(return_value=5), 7, 8)
