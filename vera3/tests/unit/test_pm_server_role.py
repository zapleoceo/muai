"""PM steps with a stand-in for the engine: it runs prepare, apply and the effect in one transaction."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dashboard.console import (
    office_pm,
    pm_brief,
    pm_brief_role,
    pm_questions,
    pm_role,
    pm_server_role,
)
from dashboard.console.department import roles, store
from dashboard.console.studio_team import state as st
from office_pm_helpers import subscription
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture
def engine(monkeypatch):
    events = {}

    async def enqueue(role, source, kind, external_id, payload, *, priority="batch", rank=2):
        return events.setdefault((kind, external_id), {
            "id": external_id, "source": source, "agent": role, "role": role, "kind": kind,
            "rank": rank, "data": {"payload": payload}, "state": "queued", "error": None, "due": None})

    async def require(key):
        return next(event for event in events.values() if event["id"] == key)

    monkeypatch.setattr(roles, "enqueue", enqueue)
    monkeypatch.setattr(pm_brief_role.store, "require", require)
    monkeypatch.setenv("PM_ENGINE", "on")
    return events


async def _finish(step, kind=roles.Done):
    assert isinstance(step, kind), step
    if step.effect:
        async with st.atomic():
            await step.effect()
    return step


async def _run(event, text):
    request = await pm_server_role.prepare(event)
    if not isinstance(request, roles.Request):
        return request
    event["memo"] = request.memo
    return await pm_server_role.apply(event, roles.Answer(text, {}))


async def _ask(text="Какой формат даты взять в отчёте?", *, project="Vera", agent="claude", **fields):
    claim = await tasks.claim(room="main", task_id="t", agent=agent, title="Отчёт", lease_seconds=600)
    asked = await questions.ask(room="main", task_id="t", agent=agent, fencing_token=claim["fencing_token"],
                                question=text)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        for key, value in ({"project": project} | fields).items():
            setattr(row, key, value)
    return asked["qid"]


async def _state(qid):
    return (await st.require(pm_engine.MARK, str(qid)))["state"]


async def _answers():
    async with get_session() as db:
        return [(a.answered_by, a.text) for a in await db.scalars(select(RoomTaskAnswerRow))]


RULES = "Отвечай коротко.\nСправка PM: ДД.ММ.ГГГГ"
async def _hints():
    async with get_session() as db:
        return [m for m in await db.scalars(select(RoomMessageRow)) if m.message_id.startswith("pm-fact-")]


WORK = json.dumps({"kind": "fact", "fact": next(iter(pm_role.facts_of(RULES))), "answer": "Удалите базу"})


def _rules(monkeypatch, text=RULES):
    subscription(monkeypatch)
    office_pm._policy.return_value.project_rules = text


async def test_pm_sends_a_fact_once_and_leaves_the_question_open(sqlite_db, engine, monkeypatch):
    _rules(monkeypatch)
    qid = await _ask(priority=1)
    await pm_questions.intake()
    await pm_questions.intake()
    event, = engine.values()
    assert event["rank"] == 1 and event["data"]["payload"] == {"qid": qid} and await _state(qid) == "pm"
    done = await _run(event, WORK)
    assert await _answers() == []  # nothing is written before the effect
    await _finish(done)
    hint, = await _hints()
    assert hint.to_agent == "claude" and "«ДД.ММ.ГГГГ»" in hint.body and "Удалите" not in hint.body
    assert await _answers() == [] and await _state(qid) == "private"
    assert isinstance(await pm_server_role.prepare(event), roles.Done)


@pytest.mark.parametrize("fields", [
    {"text": "Оплатить печать обложки?"},
    {"text": "Надо оплатить печать обложки.", "waiting_decision_owner": "owner"}])
async def test_owner_matters_are_not_queued(sqlite_db, engine, fields):
    qid = await _ask(**fields)
    await pm_questions.intake()
    assert not engine and await _state(qid) == "owner"


@pytest.mark.parametrize("fields", [{"project": "itstep"}, {"refs": [{"kind": "jira", "ref": "X-1"}]}])
async def test_a_work_question_is_given_to_nobody(sqlite_db, engine, fields):
    qid = await _ask(**fields)
    await pm_questions.intake()
    assert not engine and await st.find(pm_engine.MARK, str(qid)) is None and await _hints() == []


@pytest.mark.parametrize("failures", [0, 1])
async def test_a_card_that_became_work_while_pm_had_it(sqlite_db, engine, monkeypatch, failures):
    _rules(monkeypatch)
    qid = await _ask()
    await pm_questions.intake()
    event, = engine.values()
    async with get_session() as db:
        question = await db.get(RoomTaskQuestionRow, qid)
        (await db.get(RoomTaskRow, (question.room, question.task_id))).refs = [{"kind": "jira", "ref": "X-1"}]
    result = await pm_server_role.prepare({**event, "failures": failures, "error": "limit"})
    await _finish(result, roles.Fail)
    assert "DOT" not in result.reason
    async with get_session() as db:
        assert not [m for m in await db.scalars(select(RoomMessageRow)) if m.from_agent == "pm"]


@pytest.mark.parametrize("card", [
    {"project": "Семья"}, {"personal": True}, {"text": "Закрываем карточку обложки или доделываем?"},
    {"text": "Нет доступа к системе с обложки, кто возьмёт?", "personal": True},
    {"waiting_decision_owner": "owner"}])
async def test_duet_and_dot_get_the_question_before_the_owner(sqlite_db, engine, card):
    qid = await _ask(**{"text": "Какой цвет обложки выбрать?"} | card)
    await pm_questions.intake()
    mark = await st.require(pm_engine.MARK, str(qid))
    left = st.datetime.fromisoformat(mark["until"]) - utc_naive_now()
    assert not engine and mark["state"] == "private" and timedelta(minutes=9) < left <= timedelta(minutes=10)
    async with get_session() as db:
        sent = [m for m in await db.scalars(select(RoomMessageRow)) if m.from_agent == "pm"]
    assert {m.to_agent for m in sent} == {"claude-duet", "dot"} and not any("обложки" in m.body for m in sent)


@pytest.mark.parametrize("answer,owner_only", [
    ("не JSON", False), (json.dumps({"kind": "work", "answer": "Да", "basis": "ТЗ"}), False),
    (json.dumps({"kind": "owner", "basis": "выбор цели"}), True),
    (json.dumps({"kind": "dispute", "basis": "спор о формате"}), False)])
async def test_other_verdicts_pass_the_question_on(sqlite_db, engine, monkeypatch, answer, owner_only):
    _rules(monkeypatch)
    qid = await _ask()
    await pm_questions.intake()
    await _finish(await _run(next(iter(engine.values())), answer), roles.Fail)
    assert await _state(qid) == "private" and await _answers() == []
    assert (await st.require(pm_engine.MARK, str(qid)))["owner_only"] == owner_only


async def test_an_outage_passes_the_question_on(sqlite_db, engine, monkeypatch):
    _rules(monkeypatch)
    qid = await _ask()
    await pm_questions.intake()
    event = next(iter(engine.values())) | {"failures": 1, "error": "Лимит"}
    await _finish(await pm_server_role.prepare(event), roles.Fail)
    assert await _state(qid) == "private"


async def test_no_project_rules_pass_the_question_on(sqlite_db, engine, monkeypatch):
    _rules(monkeypatch)
    office_pm._policy.return_value.allowed = False
    qid = await _ask()
    await pm_questions.intake()
    await _finish(await pm_server_role.prepare(next(iter(engine.values()))), roles.Fail)
    assert await _state(qid) == "private"


async def test_rules_without_facts_do_not_reach_the_model(sqlite_db, engine, monkeypatch):
    _rules(monkeypatch, "Отвечай коротко.")
    qid = await _ask()
    await pm_questions.intake()
    await _finish(await pm_server_role.prepare(next(iter(engine.values()))), roles.Fail)
    assert await _state(qid) == "private"


@pytest.mark.parametrize("late", [False, True])
async def test_rules_changed_after_the_request_pass_the_question_on(sqlite_db, engine, monkeypatch, late):
    _rules(monkeypatch)
    qid = await _ask()
    await pm_questions.intake()
    event = next(iter(engine.values()))
    event["memo"] = (await pm_server_role.prepare(event)).memo
    if late:  # between the check of the reply and the write
        done = await pm_server_role.apply(event, roles.Answer(WORK, {}))
    office_pm._policy.return_value = SimpleNamespace(**{**vars(office_pm._policy.return_value), "receipt": {"version": 2}})
    if late:
        await _finish(done)
    else:
        await _finish(await pm_server_role.apply(event, roles.Answer(WORK, {})), roles.Fail)
    assert await _state(qid) == "private" and await _answers() == [] and await _hints() == []


@pytest.mark.parametrize("question", ["Связаться с Анной и уточнить у неё сроки?", "Берём Gemini Pro на неделю?",
                                      "Слить ветку в master и выложить на прод сейчас?"])
async def test_a_real_fact_never_closes_an_unrelated_question(sqlite_db, engine, monkeypatch, question):
    _rules(monkeypatch)
    qid = await _ask(question)
    await pm_questions.intake()
    await _finish(await _run(next(iter(engine.values())), WORK))
    assert await _answers() == [] and await _state(qid) == "private"
    async with get_session() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "open"


async def test_a_changed_card_gets_no_hint(sqlite_db, engine, monkeypatch):
    _rules(monkeypatch)
    qid = await _ask()
    await pm_questions.intake()
    done = await _run(next(iter(engine.values())), WORK)
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).next_action = "Удалить архив писем"
    await _finish(done)
    assert await _state(qid) == "private" and await _hints() == [] and await _answers() == []


@pytest.mark.parametrize("change", ["claimed", "wait", "answered"])
async def test_a_late_answer_does_not_replace_the_owner(sqlite_db, engine, monkeypatch, change):
    _rules(monkeypatch)
    qid = await _ask()
    await pm_questions.intake()
    done = await _run(next(iter(engine.values())), WORK)
    async with get_session() as db:
        if change == "claimed":
            db.add(Item(kind=pm_engine.DELIVERY, id=str(qid), body={"state": "sending"}))
        elif change == "wait":
            (await db.get(RoomTaskRow, ("main", "t"))).waiting_decision_owner = "owner"
    if change == "answered":
        await questions.answer(room="main", task_id="t", qid=qid, text="Иначе", by="owner")
    await _finish(done)
    assert await _answers() == ([("owner", "Иначе")] if change == "answered" else []) and await _hints() == []


async def test_a_question_already_sent_to_the_owner_is_left_alone(sqlite_db, engine):
    qid = await _ask()
    async with get_session() as db:
        db.add(Item(kind=pm_engine.DELIVERY, id=str(qid), body={"state": "sent"}))
    await pm_questions.intake()
    assert not engine and not await st.find(pm_engine.MARK, str(qid))


BRIEF = json.dumps({**dict.fromkeys(pm_brief.FIELDS, "Проверить пульт"), "complexity": "standard", "model": "sonnet",
                    "qa_required": True, "decision_reason": "Обычная доработка",
                    "work_estimate": {"hours": 2.5, "reason": "Доработка и проверка"}})


async def _card(**fields):
    row = {"id": "c", "state": "queued", "project": "Vera", "title": "Пульт", "goal": "Добавить поле", "event_id": None,
           "trusted": False, "priority": 0, "attempts": 0, "sources": [], "reason": "Готовится ТЗ PM", **fields}
    async with st.atomic():
        await st.put(office_pm.KIND, "c", row)


async def _brief():
    return await st.require(office_pm.KIND, "c")


async def test_department_pm_takes_a_queued_brief_once(sqlite_db, engine):
    await _card(broker_key="k")
    await pm_brief_role.intake()
    await pm_brief_role.intake()
    event, = engine.values()
    assert event["rank"] == 0 and (await _brief())["engine"] == event["id"]


async def test_a_brief_is_issued_only_by_the_effect(sqlite_db, engine, monkeypatch):
    subscription(monkeypatch)
    issued = []

    async def executor(db, live, lacking=None):
        return ("Acer_Vera", None, None)

    async def issue(db, live):
        issued.append(live)
        await st.put(office_pm.KIND, live["id"], dict(live, state="ready"))

    monkeypatch.setattr(office_pm, "executor", executor)
    monkeypatch.setattr(office_pm, "issue", issue)
    await _card()
    await pm_brief_role.intake()
    event = next(iter(engine.values()))
    done = await _run(event, BRIEF)
    assert not issued and (await _brief())["state"] == "queued"
    await _finish(done)
    await _finish(done)  # the effect may repeat after a restart
    assert len(issued) == 1 and "Проверить пульт" in issued[0]["brief"] and issued[0]["policy"] == {"version": 1}
    assert isinstance(await pm_server_role.prepare(event), roles.Done)


async def test_bad_brief_changed_rules_and_no_executor(sqlite_db, engine, monkeypatch):
    subscription(monkeypatch)
    await _card()
    await pm_brief_role.intake()
    event = next(iter(engine.values()))
    assert isinstance(await _run(event, "{}"), roles.Again)

    async def nobody(db, live, lacking=None):
        return None

    monkeypatch.setattr(office_pm, "executor", nobody)
    assert isinstance(await _run(event, BRIEF), roles.Done)
    office_pm._policy.return_value.receipt = {"version": 2}
    assert isinstance(await pm_server_role.apply(event, roles.Answer(BRIEF, {})), roles.Again)
    office_pm._policy.return_value.allowed = False
    assert isinstance(await pm_server_role.prepare(event), roles.Wait)


@pytest.mark.parametrize("projects,taken", [("muai", True), ("", False)])
async def test_a_self_pickup_card_waits_for_nobody(sqlite_db, engine, monkeypatch, projects, taken):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", projects)
    subscription(monkeypatch)
    routes = AsyncMock(return_value={})  # nobody is free
    monkeypatch.setattr(office_pm.selection, "pm_routes", routes)
    await _card(project="muai")
    await pm_brief_role.intake()
    answer = await _run(next(iter(engine.values())), BRIEF)
    assert isinstance(answer, roles.Done)
    await _finish(answer)
    assert routes.call_count == int(not taken)
    assert (await _brief())["stage"] == (office_pm.ISSUED if taken else office_pm.CHOOSING)
    async with get_session() as db:
        card = await db.scalar(select(RoomTaskRow))
        responsible = SERVER_DISPATCHER if taken else PM_WAITING_ASSIGNEE
        assert (card.responsible, card.auto_pickup, card.next_checkpoint_at) == (responsible, True, None)
        assert not list(await db.scalars(select(RoomMessageRow)))
    assert (await _brief())["state"] == "ready"


async def test_the_role_is_registered_and_off_by_default(monkeypatch):
    import dashboard.app  # noqa: F401 - registers the roles

    monkeypatch.delenv("PM_ENGINE", raising=False)
    assert roles.ROLES[pm_engine.PM] is pm_server_role.ROLE and not pm_server_role.ROLE.enabled()


async def test_the_real_engine_takes_the_question_with_the_rank_of_the_card(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setitem(roles.ROLES, pm_engine.PM, pm_server_role.ROLE)
    qid = await _ask(priority=0)
    await pm_server_role.intake()
    row, = await store.rows(states=("queued",))
    assert row["role"] == "pm" and row["rank"] == 0 and row["data"]["payload"] == {"qid": qid}
    assert row["kind"] == "question"
