"""A denied send does not turn an existing read-only route into an owner decision."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import pm_blocks, pm_withdraw
from dashboard.console.department import roles
from question_kit import for_the_owner
from sqlalchemy import select
from test_pm_blocks import _block
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import agent_answer, personal_keepers, pm_engine
from vera_shared.office.question_route import first_responder
from vera_shared.room import questions
from vera_shared.room.messages import add_message
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
Q116 = (
    "Каким доступным штатным каналом передать оператору DOT запрос на read-only замер Gmail: "
    "отправку через Office заблокировала проверка разрешений, а одобрение в этой сессии недоступно? "
    "Выпуск и режим on подтверждены на момент выкладки; осталось сверить текущий SHA и режим, "
    "затем связать окончательное безопасное решение, естественный callback и снятие UNREAD "
    "у одной свежей обычной квитанции.")
RECEIPT = (
    "DOT retains private read-only monitoring, no fake callback, no replay, no changed Gmail scopes/permissions. "
    "Q116 is technical channel resolved via this Room reply; PM please withdraw Q116 and leave original in genuine wait.")


async def _question(text: str = Q116, *, matter: str | None = None) -> int:
    await _block(reason="Room send denied; действующий доступ у DOT, нужен read-only замер")
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        block = await pm_blocks._last_block(db, task)
        await pm_blocks._ask(db, pm_blocks.Found(task, block, block.text, set(), False), text)
        qid = await db.scalar(select(Question.qid))
        if matter:
            await record_event(db, room="main", task_id="t", kind="metadata_updated", agent="pm",
                               data={"qid": qid, "matter": matter})
    return qid


async def _receipt(qid: int, *, agent: str = "dot", session: str = "DOT", text: str = RECEIPT,
                   reply: bool = True) -> int:
    async with get_session() as db:
        row = await add_message(db, room="main", task_id="t", message_id=f"receipt-{qid}",
                                from_agent=agent, to_agent="pm", status="info", body=text,
                                in_reply_to=pm_engine.request_id(qid, agent) if reply else None)
        row.from_session = session
        await db.flush()
        return row.id


async def _status(qid: int) -> str:
    async with get_session() as db:
        return (await db.get(Question, qid)).status


async def test_pm_withdraws_accepted_route_without_finishing_callback(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")
    monkeypatch.setattr("dashboard.tasks_service._board._ttl", 0)
    qid = await _question()
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        question = await db.get(Question, qid)
        assert await first_responder(db, task, question) == pm_engine.WITH_PRIVATE
        task.waiting_until = utc_naive_now() + timedelta(hours=4)
        task.waiting_decision_owner, task.waiting_reason = "DOT", "Ждём естественный callback/UNREAD"
        token, until = task.fencing_token, task.waiting_until
    await for_the_owner()  # reproduces the erroneous timeout escalation
    async with client(console_app()) as api:
        before = (await api.get("/console/api/desktop/questions")).json()["items"]
        assert [row["qid"] for row in before] == [qid]
        source = await _receipt(qid)
        await pm_withdraw.intake()
        await pm_withdraw.intake()
        assert (await api.get("/console/api/desktop/questions")).json()["items"] == []
        board = (await api.get("/console/api/queue/board")).json()
        assert board["counts"]["me"] == 0
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        assert (task.status, task.fencing_token, task.waiting_until) == ("blocked", token, until)
        assert task.waiting_decision_owner == "DOT"
        assert await _status(qid) == "withdrawn"
        assert not list(await db.scalars(select(Answer)))
        events = list(await db.scalars(select(Event).where(Event.kind == "question_closed")))
        assert len(events) == 1 and events[0].agent == "pm"
        assert events[0].fencing_token == token and events[0].data["source"] == source


@pytest.mark.parametrize("fields", [
    {"agent": "codex"}, {"session": "developer"}, {"reply": False},
    {"text": "Проверяю доступ, ответа пока нет."}, {"text": "Маршрут не решён, не беру наблюдение."}])
async def test_discussion_or_unverified_sender_does_not_withdraw(sqlite_db, monkeypatch, fields):
    monkeypatch.setenv("PM_ENGINE", "off")
    qid = await _question()
    await _receipt(qid, **fields)
    await pm_withdraw.intake()
    assert await _status(qid) == "open"


@pytest.mark.parametrize("text,matter", [
    ("Дать новый доступ оператору для read-only замера?", "access"),
    ("Оплатить оператору read-only замер?", "payment"),
    ("Удалить старую базу для read-only замера?", "deletion"),
    (Q116, "choice"), (Q116, "access"), (Q116, "payment")])
async def test_protected_decisions_stay_open_even_if_model_says_settled(sqlite_db, text, matter):
    qid = await _question(text, matter=matter)
    source = await _receipt(qid)
    event = {"data": {"payload": {"qid": qid}}}
    request = await pm_withdraw.prepare(event)
    event["memo"] = request.memo
    done = await pm_withdraw.apply(event, roles.Answer(json.dumps(
        {"kind": "settled", "ref": str(source), "text": "Принято"}), {}))
    await done.effect()
    await pm_withdraw.intake()
    assert await _status(qid) == "open"
    async with get_session() as db:
        with pytest.raises(questions.QuestionState, match="решает только Дима"):
            await agent_answer.submit_in(db, "main", "t", qid, "Да", "dot", {"session": "DOT"})


async def test_stale_fencing_does_not_withdraw(sqlite_db):
    qid = await _question()
    source = await _receipt(qid)
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        token = task.fencing_token
        task.fencing_token += 1
    await pm_withdraw._take_back(qid, "Принято", source, expected_fencing_token=token, technical=True)
    assert await _status(qid) == "open"
    await pm_withdraw._take_back(qid, "Принято", source, expected_fencing_token=token + 1, technical=True)
    assert await _status(qid) == "withdrawn"


@pytest.mark.parametrize("personal", [False, True])
async def test_added_curator_is_refreshed_from_project_policy(sqlite_db, personal):
    qid = await _question()
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        task.personal = personal
        db.add(Item(kind=personal_keepers.KIND, id=personal_keepers.IDENT,
                    body={"sessions": ["dot-monitor"]}))
    await _receipt(qid, session="dot-monitor")
    await pm_withdraw.intake()
    assert await _status(qid) == "withdrawn"


async def test_model_result_is_fenced_against_later_claim(sqlite_db):
    qid = await _question("Какой формат даты?")
    source = await _receipt(qid)
    event = {"data": {"payload": {"qid": qid}}}
    event["memo"] = (await pm_withdraw.prepare(event)).memo
    done = await pm_withdraw.apply(event, roles.Answer(json.dumps(
        {"kind": "settled", "ref": str(source), "text": "Ответ получен"}), {}))
    async with get_session() as db:
        (await db.get(Task, ("main", "t"))).fencing_token += 1
    await done.effect()
    assert await _status(qid) == "open"


async def test_a_reply_to_another_curator_cannot_take_the_route(sqlite_db):
    qid = await _question()
    source = await _receipt(qid)
    async with get_session() as db:
        (await db.get(RoomMessageRow, source)).in_reply_to = pm_engine.request_id(qid, "claude-duet")
    await pm_withdraw.intake()
    assert await _status(qid) == "open"


async def test_existing_route_goes_to_curators_before_pm_model(sqlite_db):
    qid = await _question("Which operator owns the existing read-only route?")
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        assert await first_responder(db, task, await db.get(Question, qid)) == pm_engine.WITH_PRIVATE


async def test_curator_can_correct_model_only_classification(sqlite_db):
    qid = await _question()
    async with get_session() as db:
        db.add(Item(kind=pm_engine.MARK, id=str(qid), body={"state": "owner", "owner_only": True}))
    async with get_session() as db:
        await agent_answer.submit_in(db, "main", "t", qid, "Маршрут найден", "dot", {"session": "DOT"})
    assert await _status(qid) == "answered"
    async with get_session() as db:
        assert list(await db.scalars(select(Answer.answered_by))) == ["dot"]


async def test_contextual_owner_decision_is_not_a_technical_withdrawal(sqlite_db):
    qid = await _question("Which operator owns the existing read-only route?")
    async with get_session() as db:
        (await db.get(Task, ("main", "t"))).next_action = "Grant the operator new access"
    await _receipt(qid)
    await pm_withdraw.intake()
    assert await _status(qid) == "open"
