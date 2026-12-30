"""An answer of PM continues the work and is never read as a decision of the owner."""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import activity, pm_questions, stuck, writer_kind
from dashboard.console.department import roles
from dashboard.console.queue_view import board_view
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskRow,
)
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.inbox import live_dispatcher
from vera_shared.office import (
    agent_answer,
    pm_engine,
    question_handoff,
    question_matter,
)
from vera_shared.pult_bridge import SEAT
from vera_shared.room import messages, owner_block, question_view, questions, tasks
from vera_shared.room.answer_requeue import ANSWERED_PRIORITY, requeue_after_answer
from vera_shared.room.attention import attention_dict
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help import hold

pytestmark = pytest.mark.asyncio
R, T = "main", "t"


@pytest.fixture(autouse=True)
def _own_words(monkeypatch):
    """The text that PM writes for the owner is checked in test_pm_owner_text."""
    monkeypatch.setattr(bot.owner_text, "pm_writes", lambda *_: False)


async def _ask(text="Какой формат даты?", *, expired=True, **fields):
    claim = await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600)
    asked = await questions.ask(room=R, task_id=T, agent="claude", fencing_token=claim["fencing_token"], question=text)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        for key, value in ({"priority": 2, "auto_pickup": False} | fields).items():
            setattr(row, key, value)
        if expired:
            row.lease_until = utc_naive_now() - timedelta(minutes=1)
    return asked["qid"]


async def _answer(qid, by, text="ДД.ММ"):
    return await questions.answer(room=R, task_id=T, qid=qid, text=text, by=by)


async def _all(model):
    async with get_session() as db:
        return list(await db.scalars(select(model)))


async def test_pm_returns_the_card_without_the_rights_of_the_owner(sqlite_db):
    await _answer(await _ask(), "pm")
    row, = await _all(RoomTaskRow)
    assert row.status == "open" and row.priority == 2 and not row.auto_pickup
    back, = (e for e in await _all(RoomTaskEventRow) if (e.data or {}).get("requeue"))
    assert back.data["requeue"] == owner_block.PM_REQUEUE and back.text.startswith("PM ответил")
    answered, = (e for e in await _all(RoomTaskEventRow) if e.kind == "answered")
    assert answered.agent == "pm" and answered.source_kind == "service"
    note = (await _all(RoomMessageRow))[-1]
    assert "не согласие владельца" in note.body and note.from_agent == "pm"
    async with get_session() as db:
        assert await db.scalar(select(owner_block.answer_requeued(RoomTaskRow.room, RoomTaskRow.task_id)))
        assert question_view.answered_instead(await question_view.list_questions(db, R, T)) == "PM"


@pytest.mark.parametrize("by", ["pm", "claude-duet"])
@pytest.mark.parametrize("fields,free", [
    ({"project": "muai"}, True), ({"project": "vera"}, False),
    ({"project": "muai", "responsible": "claude-1", "waiting_reason": ASSIGNED}, False)])
async def test_a_muai_card_is_free_after_the_answer_unless_the_owner_assigned_it(sqlite_db, by, fields, free):
    await _answer(await _ask(**fields), by)
    row, = await _all(RoomTaskRow)
    assert row.status == "open" and row.priority == 2 and row.auto_pickup == free


async def test_the_owner_still_raises_the_card(sqlite_db):
    await _answer(await _ask(), "owner")
    row, = await _all(RoomTaskRow)
    assert row.priority == ANSWERED_PRIORITY and row.auto_pickup


async def test_pm_does_not_lift_a_wait_for_the_owner(sqlite_db):
    until = utc_naive_now() + timedelta(hours=1)
    qid = await _ask(waiting_decision_owner="owner", waiting_reason="выбор", waiting_until=until)
    await _answer(qid, "pm")
    row, = await _all(RoomTaskRow)
    assert row.status == "blocked" and row.waiting_decision_owner == "owner" and row.waiting_until == until
    assert not [e for e in await _all(RoomTaskEventRow) if (e.data or {}).get("requeue")]


async def test_the_same_words_of_the_owner_are_a_new_answer(sqlite_db):
    qid = await _ask()
    for by in ("pm", "pm", "owner", "owner", "pm"):
        await _answer(qid, by)
    assert [a.answered_by for a in await _all(RoomTaskAnswerRow)] == ["pm", "owner"]
    async with get_session() as db:
        assert not question_view.answered_instead(await question_view.list_questions(db, R, T))


@pytest.mark.parametrize("asked", [hold.UNCERTAIN_QUESTION, "Какой отчёт?"])
@pytest.mark.parametrize("by,lifted", [("pm", False), ("claude-duet", False), ("owner", True)])
async def test_only_the_owner_confirms_a_voice_task(sqlite_db, by, lifted, asked):
    qid = await _ask()
    async with get_session() as db:
        question = await db.get(Question, qid)
        question.asked_by, question.question, question.status = hold.AGENT, asked, "answered"
        db.add(RoomTaskAnswerRow(qid=qid, text="да", answered_by=by))
    step = hold.lift_hold(R, T, "Сделать") if asked == hold.UNCERTAIN_QUESTION else hold.take_details(R, T)
    assert await step is lifted


@pytest.mark.parametrize("by,label", [("pm", "PM ответил"), ("claude-duet", "claude-duet ответил"),
                                      ("owner", "Владелец ответил"), ("dot-attested", "Владелец ответил")])
def test_the_feed_names_who_answered(by, label):
    assert activity._label("answered", by) == label and activity._label("done", by) == activity.LABELS["done"]
    assert "pm" in writer_kind.NOT_EXECUTORS


async def test_an_agent_answer_follows_the_rules_of_pm(sqlite_db):
    qid = await _ask()
    await _answer(qid, "claude-duet")
    row, = await _all(RoomTaskRow)
    assert row.status == "open" and row.priority == 2 and not row.auto_pickup
    answered, = (e for e in await _all(RoomTaskEventRow) if e.kind == "answered")
    assert answered.agent == "claude-duet" and answered.source_kind == "agent"
    assert "не согласие владельца" in (await _all(RoomMessageRow))[-1].body
    with pytest.raises(questions.QuestionState):
        await _answer(qid, "dot", "Иначе")
    await _answer(qid, "owner")  # the same words, now a decision
    assert [a.answered_by for a in await _all(RoomTaskAnswerRow)] == ["claude-duet", "owner"]
    assert (await _all(RoomTaskRow))[0].priority == ANSWERED_PRIORITY


@pytest.mark.parametrize("by,priority", [("pm", 2), ("claude-duet", 2), ("owner", ANSWERED_PRIORITY)])
async def test_a_card_freed_later_remembers_who_answered(sqlite_db, by, priority):
    qid = await _ask(expired=False)
    await _answer(qid, by)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        assert row.lease_holder  # the holder left without reading the answer
        row.lease_until = utc_naive_now() - timedelta(minutes=1)
        assert await requeue_after_answer(db, row, qid)
        assert row.priority == priority and row.auto_pickup == (by == "owner")


async def test_an_agent_does_not_lift_a_wait_for_the_owner(sqlite_db):
    await _answer(await _ask(waiting_decision_owner="owner", waiting_reason="выбор"), "claude-duet")
    row, = await _all(RoomTaskRow)
    assert row.status == "blocked" and row.waiting_decision_owner == "owner"


@pytest.mark.parametrize("by", ["pm", "claude-duet", "owner"])
async def test_the_hourly_report_does_not_turn_an_answer_into_consent(sqlite_db, by):
    from dashboard.office_hourly_service import build_report

    await _answer(await _ask(), by)
    now = utc_naive_now() + timedelta(seconds=1)
    rows, asked, events = [await _all(model) for model in (RoomTaskRow, Question, RoomTaskEventRow)]
    report = build_report(rows, {(R, T): await _attention()}, asked, events, now)
    assert report.cards and not [e for e in report.results if e.kind == "answered"]
    shown = " ".join(str(card.info) for card in report.cards)
    assert "ладелец ответил" not in shown and "согласи" not in shown


async def _attention():
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, T))
        return (await attention_map(db, [row], utc_naive_now()))[R, T]


async def _reply(qid, agent="dot", status="blocked", to=None, body="Нужен выбор цели", repeat=False, session="DOT"):
    await messages.post_message(
        room=R, message_id=f"{agent}-{status}-{to}-{repeat}", from_agent=agent, task_id=T, status=status, body=body,
        from_session=session if agent == "dot" else None,
        in_reply_to=to or pm_engine.request_id(qid, agent, repeat=repeat))


async def test_the_card_says_who_has_the_question(sqlite_db, monkeypatch):
    qid = await _ask()
    monkeypatch.delenv("PM_ENGINE", raising=False)
    assert (await _attention()).question_with == "Duet и Dot"
    monkeypatch.setenv("PM_ENGINE", "on")
    await _mark(qid, "pm")
    seen = await _attention()
    assert seen.state == "waiting" and seen.question_with == "PM" and seen.label_ru.startswith("вопрос у PM")
    await _mark(qid, "private", until="2020-01-01T00:00:00")
    await _old(qid, 600)
    assert (await _attention()).question_with == "Duet и Dot"  # no deadline makes it the owner's
    await _reply(qid)
    assert (await _attention()).state == "needs_owner"


async def test_one_question_with_the_owner_is_enough(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    await _mark(await _ask(), "pm")
    async with get_session() as db:
        db.add(Question(room=R, task_id=T, asked_by="claude", question="Ещё?", status="open", asked_at=utc_naive_now()))
        await db.flush()
        second = await db.scalar(select(Question.qid).order_by(Question.qid.desc()))
    await _mark(second, "owner")
    assert (await _attention()).state == "needs_owner"


@pytest.mark.parametrize("engine,holder", [("on", "PM"), ("off", "Duet и Dot")])
async def test_the_board_shows_the_holder(sqlite_db, monkeypatch, engine, holder):
    monkeypatch.setenv("PM_ENGINE", engine)
    qid = await _ask()
    if engine == "on":
        await _mark(qid, "pm")
    item, = (await board_view(utc_naive_now())).items
    assert item.owner_signal is None and not item.asks_owner and item.waits_for.kind == "agent"
    assert item.question_with == holder


async def _old(qid, minutes):
    async with get_session() as db:
        (await db.get(Question, qid)).asked_at = utc_naive_now() - timedelta(minutes=minutes)


async def _mark(qid, state, **body):
    async with get_session() as db:
        await db.merge(Item(kind=pm_engine.MARK, id=str(qid), body={
            "state": state, "at": utc_naive_now().isoformat(timespec="seconds"), **body}))


async def _sent(message_id=5):
    return await bot.send_next(AsyncMock(return_value=message_id), 7, 8)


async def _asked():
    return [(m.to_agent, m.message_id.endswith("-2")) for m in await _all(RoomMessageRow) if m.from_agent == "pm"]


@pytest.mark.parametrize("engine,state", [("on", None), ("on", "pm"), ("drain", "pm"), ("off", "pm")])
async def test_the_bot_hands_over_what_pm_did_not_finish(sqlite_db, monkeypatch, engine, state):
    """The dashboard is stopped or PM is too slow. The bot alone gives the question to Duet and DOT, not to the owner."""
    monkeypatch.setenv("PM_ENGINE", engine)
    qid = await _ask()
    if state:
        await _mark(qid, state)
    assert not await _sent() and await _asked() == []
    await _old(qid, 4)
    for _ in range(3):
        assert not await _sent()
    assert await _asked() == [("claude-duet", False), ("dot", False)]
    assert (await _attention()).question_with == "Duet и Dot"


@pytest.mark.parametrize("worker", ["ready", "absent", "stale", "stopped_after_offer", "paused_after_offer", "owner_paused"])
async def test_dispatcher_acknowledges_one_pm_question_or_leaves_it_to_curators(sqlite_db, worker):
    qid = await _ask(project="muai", expired=False)
    await _old(qid, 4)
    await _mark(qid, pm_engine.WITH_PM, task_id=T)
    now = utc_naive_now()
    if worker != "absent":
        await question_handoff.poll_dispatcher(now - timedelta(minutes=1) if worker == "stale" else now)
    else:
        async with get_session() as db:
            db.add(Item(kind=live_dispatcher.KIND, id=live_dispatcher.KEY,
                        body={"mode": "live", "status": "ok", "checked_at": now.isoformat()}))

    assert await question_handoff.route_next(now, set())
    if worker in {"ready", "stopped_after_offer", "paused_after_offer", "owner_paused"}:
        assert (await _attention()).question_with == "Server_Dispatcher" and await _asked() == []
        if worker == "ready":
            await question_handoff.poll_dispatcher(now)
            await question_handoff.poll_dispatcher(now)
        elif worker == "stopped_after_offer":
            assert await question_handoff.route_next(now + timedelta(seconds=25), set())
        elif worker == "paused_after_offer":
            async with get_session() as db:
                db.add(Item(kind=live_dispatcher.CONTROL_KIND, id=live_dispatcher.KEY, body={"mode": "paused"}))
            await question_handoff.poll_dispatcher(now)
            assert await question_handoff.route_next(now, set())
        else:
            from vera_shared.room import owner_actions

            await owner_actions.pause_by_owner(room=R, task_id=T, reason="Подождать")
            await question_handoff.poll_dispatcher(now)
            assert not await question_handoff.route_next(now + timedelta(minutes=1), set())
            assert await _asked() == []
            assert (await _attention()).question_with == "Server_Dispatcher"
            return

    assert await _asked() == [("claude-duet", False), ("dot", False)]
    async with get_session() as db:
        mark = (await db.get(Item, (pm_engine.MARK, str(qid)))).body
        card = await db.get(RoomTaskRow, (R, T))
        assert card.lease_holder == "claude" and card.fencing_token == 1
    assert mark["state"] == pm_engine.WITH_PRIVATE
    assert bool(mark.get("dispatcher_ack_at")) == (worker == "ready")
    if worker == "ready":
        assert mark["dispatcher_pass"] == "no_confirmed_answer"
    assert [q.qid for q in await _all(Question)] == [qid]
    assert not await _sent()
    await _reply(qid)
    assert await _sent() and not await _sent()


@pytest.mark.parametrize("mode", ["poll_after_private", "bot_after_owner_delivery"])
async def test_dispatcher_stage_reads_the_latest_mark_and_delivery_after_lock(sqlite_db, monkeypatch, mode):
    qid = await _ask(project="muai", expired=False)
    await _old(qid, 4)
    await _mark(qid, pm_engine.WITH_PM, task_id=T)
    now = utc_naive_now()
    await question_handoff.poll_dispatcher(now)
    assert await question_handoff.route_next(now, set())
    original = question_handoff._lock_candidate

    async def competing_write(db, query):
        ident = await original(db, query)
        assert ident == qid
        mark = await db.get(Item, (pm_engine.MARK, str(qid)))
        if mode == "poll_after_private":
            mark.body = {**mark.body, "state": pm_engine.WITH_PRIVATE, "dispatcher_ack_at": "first"}
        else:
            db.add(Item(kind=pm_engine.DELIVERY, id=str(qid), body={"state": "sent"}))
        await db.flush()
        return ident

    monkeypatch.setattr(question_handoff, "_lock_candidate", competing_write)
    if mode == "poll_after_private":
        await question_handoff.poll_dispatcher(now)
    else:
        assert await question_handoff.route_next(now + timedelta(minutes=1), set())
    async with get_session() as db:
        mark = (await db.get(Item, (pm_engine.MARK, str(qid)))).body
        if mode == "poll_after_private":
            assert mark["state"] == pm_engine.WITH_PRIVATE and mark["dispatcher_ack_at"] == "first"
        else:
            assert mark["state"] == pm_engine.WITH_DISPATCHER and not mark.get("dispatcher_ack_at")
    assert await _asked() == []


async def test_dispatcher_stage_falls_back_when_the_card_changes_project(sqlite_db):
    qid = await _ask(project="muai", expired=False)
    await _old(qid, 4)
    await _mark(qid, pm_engine.WITH_PM, task_id=T)
    now = utc_naive_now()
    await question_handoff.poll_dispatcher(now)
    assert await question_handoff.route_next(now, set())
    assert (await _attention()).question_with == "Server_Dispatcher"
    async with get_session() as db:
        (await db.get(RoomTaskRow, (R, T))).project = "vera"

    await question_handoff.poll_dispatcher(now)
    assert await _asked() == []
    assert await question_handoff.route_next(now, set())
    assert not await question_handoff.route_next(now, set())
    async with get_session() as db:
        mark = (await db.get(Item, (pm_engine.MARK, str(qid)))).body
        assert (mark["state"], mark["room"], mark["task_id"], mark["qid"]) == (pm_engine.WITH_PRIVATE, R, T, qid)
        assert not mark.get("dispatcher_ack_at")
    assert await _asked() == [("claude-duet", False), ("dot", False)]


async def test_valid_pm_hint_passes_directly_to_curators_even_with_a_ready_dispatcher(sqlite_db, monkeypatch):
    qid = await _ask(project="muai", expired=False)
    await _mark(qid, pm_engine.WITH_PM, task_id=T)
    await question_handoff.poll_dispatcher(utc_naive_now())
    policy = NS(allowed=True, receipt={"version": 1}, project_rules="")
    monkeypatch.setattr(pm_questions.office_pm, "_policy", AsyncMock(return_value=policy))
    monkeypatch.setattr(pm_questions.pm_role, "question_verdict", lambda *_: NS(text="ДД.ММ"))
    event = {"data": {"payload": {"qid": qid}}, "memo": {"basis": policy.receipt}}
    done = await pm_questions.apply(event, roles.Answer("mock", {}))
    assert isinstance(done, roles.Done) and done.effect is not None
    async with st.atomic():
        await done.effect()

    assert (await _attention()).question_with == "Duet и Dot"
    sent = [msg for msg in await _all(RoomMessageRow) if msg.from_agent == pm_engine.PM]
    assert [(msg.to_agent, msg.status) for msg in sent] == [("claude-duet", "question"), ("dot", "question"),
                                                            ("claude", "info")]
    assert "ДД.ММ" in sent[-1].body
    assert [q.status for q in await _all(Question)] == ["open"]
    assert not await _sent()


@pytest.mark.parametrize("worker", ["dispatcher", "fallback"])
async def test_dispatcher_stage_keeps_a_new_direct_owner_route(sqlite_db, monkeypatch, worker):
    qid = await _ask(project="muai", expired=False)
    await _old(qid, 4)
    await _mark(qid, pm_engine.WITH_PM, task_id=T)
    now = utc_naive_now()
    await question_handoff.poll_dispatcher(now)
    assert await question_handoff.route_next(now, set())
    assert (await _attention()).question_with == "Server_Dispatcher"

    monkeypatch.setattr(question_matter, "from_outsider", AsyncMock(return_value=True))
    async with get_session() as db:
        await record_event(db, room=R, task_id=T, kind="metadata_updated", agent="claude",
                           data={"qid": qid, "matter": "access"})
    if worker == "dispatcher":
        await question_handoff.poll_dispatcher(now)
    else:
        assert await question_handoff.route_next(now + timedelta(minutes=1), set())

    async with get_session() as db:
        mark = (await db.get(Item, (pm_engine.MARK, str(qid)))).body
        assert mark["state"] == pm_engine.WITH_OWNER and not mark.get("dispatcher_ack_at")
        assert await db.get(Item, (pm_engine.DELIVERY, str(qid))) is None
    assert await _asked() == []
    assert (await _attention()).state == "needs_owner"
    assert await _sent() and not await _sent()


async def test_on_a_personal_card_silence_brings_one_repeat_and_never_the_owner(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask(personal=True)
    await _old(qid, 4)
    assert not await _sent()
    real = utc_naive_now
    for days in (0.01, 0.02, 1, 3, 30):
        monkeypatch.setattr(bot, "utc_naive_now", lambda days=days: real() + timedelta(days=days))
        assert not await _sent()
    assert await _asked() == [("claude-duet", False), ("dot", False), ("claude-duet", True), ("dot", True)]
    assert (await _attention()).question_with == "Duet и Dot"
    await _reply(qid, "claude-duet", repeat=True)  # the answer to the repeat counts too
    assert await _sent() and not await _sent()


async def test_a_failed_handover_does_not_stop_a_question_for_the_owner(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setattr(bot, "route_next", AsyncMock(side_effect=RuntimeError))
    await _mark(await _ask(), "owner")
    assert await _sent()


MODES = pytest.mark.parametrize("engine,minutes", [("off", 0), ("on", 4), ("drain", 4)])  # off, or a stopped dashboard


@MODES
@pytest.mark.parametrize("card", [
    {"text": "Закрываем карточку или доделываем?"}, {"text": "Нет доступа к серверу, кто возьмёт?"},
    {"text": "Какой формат даты?"}, {"waiting_decision_owner": "owner"}, {"personal": True}])
async def test_without_pm_a_technical_question_goes_to_the_curators(sqlite_db, monkeypatch, engine, minutes, card):
    monkeypatch.setenv("PM_ENGINE", engine)
    await _old(await _ask(**card), minutes)
    for _ in range(3):
        assert not await _sent()
    assert await _asked() == [("claude-duet", False), ("dot", False)]
    assert (await _attention()).question_with == "Duet и Dot"


@MODES
@pytest.mark.parametrize("card", [
    {"text": "Разрешаете выдать подрядчику доступ к серверу?"},
    {"text": "Удалить старую базу?"},
    {"text": "Надо удалить старую базу.", "waiting_decision_owner": "owner"},
    {"text": "Удалить архив писем?", "personal": True}])
async def test_without_pm_the_matters_of_the_owner_reach_him_once(sqlite_db, monkeypatch, engine, minutes, card):
    monkeypatch.setenv("PM_ENGINE", engine)
    await _old(await _ask(**card), minutes)
    assert await _sent() and not await _sent() and await _asked() == []
    assert (await _attention()).state == "needs_owner"


@MODES
@pytest.mark.parametrize("card", [{"text": "Оплатить домен?"}, {"text": "Отправить письмо заказчику?"},
                                  {"text": "Надо оплатить домен.", "waiting_decision_owner": "owner"}])
async def test_money_and_messages_do_not_go_to_the_owner(sqlite_db, monkeypatch, engine, minutes, card):
    monkeypatch.setenv("PM_ENGINE", engine)
    await _old(await _ask(**card), minutes)
    assert not await _sent() and await _asked() == [("claude-duet", False), ("dot", False)]


WORK = pytest.mark.parametrize("card", [
    {"project": "itstep"}, {"project": "SintOS"}, {"refs": [{"kind": "jira", "ref": "X-1"}]},
    {"paths": ["https://gitlab.itstep.org/a/b"]}, {"waiting_decision_owner": "owner", "project": "itstep",
     "waiting_until": utc_naive_now() + timedelta(days=9), "waiting_reason": "решение"}])
SECRET = "Оплатить секретный счёт?"


async def _in_jira(qid):
    assert not await _sent() and await _asked() == []
    async with get_session() as db:
        assert await db.get(Item, (pm_engine.DELIVERY, str(qid))) is None
    seen, (item,) = await _attention(), (await board_view(utc_naive_now())).items
    assert seen.state == "waiting" and seen.label_ru == item.state_label == "рабочий вопрос, решается в Jira"
    assert item.state == "blocked" and not item.asks_owner and item.owner_signal is None
    assert attention_dict(seen)["state"] == "blocked" and "секретный" not in str(attention_dict(seen))


@MODES
@WORK
async def test_a_work_question_stays_in_jira(sqlite_db, monkeypatch, engine, minutes, card):
    monkeypatch.setenv("PM_ENGINE", engine)
    qid = await _ask(SECRET, **card)
    await _old(qid, minutes)
    await _in_jira(qid)
    await _old(qid, 60 * 48)
    await _in_jira(qid)


@pytest.mark.parametrize("state", ["owner", "private", "pm"])
async def test_a_card_that_became_work_later_is_not_sent(sqlite_db, monkeypatch, state):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask(SECRET, refs=[{"kind": "jira", "ref": "X-1"}])
    await _mark(qid, state, until="2020-01-01T00:00:00")
    await _old(qid, 60)
    await _reply(qid)  # not even a confirmation of a curator
    await _in_jira(qid)


@pytest.mark.parametrize("project,reminded", [("muai", True), ("itstep", False)])
async def test_no_reminder_about_a_work_question(sqlite_db, monkeypatch, project, reminded):
    monkeypatch.setattr(bot, "in_self_pickup", lambda column: column.is_not(None))
    qid = await _ask("Выдать доступ к серверу?", project=project)
    async with get_session() as db:
        db.add(Item(kind=pm_engine.DELIVERY, id=str(qid), body={"state": "sent", "room": R, "task_id": T,
                                                                    "at": "2000-01-01T00:00:00"}))
    assert bool(await _sent()) == reminded


@pytest.mark.parametrize("tid,copied", [("itstep-77", False), ("order", True)])
async def test_the_text_of_a_work_question_is_not_copied(sqlite_db, tid, copied):
    async with get_session() as db:  # an old card: new ones of this kind are refused
        db.add(RoomTaskRow(room=R, task_id=tid, title="Отчёт", created_by="claude", status="open", fencing_token=0))
    claim = await tasks.claim(room=R, task_id=tid, agent="claude", lease_seconds=600)
    asked = await questions.ask(room=R, task_id=tid, agent="claude", fencing_token=claim["fencing_token"], question=SECRET)
    saved, _ = await questions.answer(room=R, task_id=tid, qid=asked["qid"], text="секретный ответ")
    assert saved["question"] == SECRET and saved["answers"][0]["text"] == "секретный ответ"
    texts = [m.body for m in await _all(RoomMessageRow)] + [e.text or "" for e in await _all(RoomTaskEventRow)]
    assert sum("секретный" in text for text in texts) == (4 if copied else 0)


@pytest.mark.parametrize("work", [False, True])
async def test_a_voice_confirmation_is_sent_only_from_a_personal_card(sqlite_db, monkeypatch, work):
    await tasks.open_task(room=R, task_id=T, agent="vera", title="Просьба", paths=None, project="muai", next_action="x",
                          responsible="Claude", priority=0)
    await hold.ask_owner_once(R, T)
    if not work:
        assert await _sent() and (await _attention()).state == "needs_owner"
    async with get_session() as db:
        (await db.get(RoomTaskRow, (R, T))).refs = [{"kind": "jira", "ref": "X-1"}]
    await _old(1, 60 * 48)
    assert not await _sent()  # neither the question nor the reminder about a sent one
    assert (await _attention()).label_ru == "рабочий вопрос, решается в Jira"


async def test_a_voice_question_of_a_work_card_is_not_copied(sqlite_db):
    async with get_session() as db:
        db.add(RoomTaskRow(room=R, task_id="itstep-77", title="Просьба", created_by="vera", status="open", fencing_token=0))
    await hold.ask_owner_once(R, "itstep-77", SECRET)
    texts = [m.body for m in await _all(RoomMessageRow)] + [e.text or "" for e in await _all(RoomTaskEventRow)]
    assert len(texts) == 2 and "секретный" not in str(texts)


async def test_a_delivered_question_stays_with_the_owner_after_the_switch(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask()
    async with get_session() as db:
        db.add(Item(kind=pm_engine.DELIVERY, id=str(qid), body={"state": "sent"}))
    await _old(qid, 60)
    assert (await _attention()).state == "needs_owner" and not await _sent() and await _asked() == []


@pytest.mark.parametrize("answered", [False, True])
async def test_the_pult_shows_that_the_curators_are_silent(sqlite_db, monkeypatch, answered):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask()
    handed = (utc_naive_now() - timedelta(hours=2)).isoformat(timespec="seconds")
    await _mark(qid, "private", at=handed, until="2020-01-01T00:00:00")
    assert (await _attention()).label_ru.startswith("вопрос у Duet и Dot")
    assert not await _sent()  # the repeat
    if answered:
        await _reply(qid, status="in_progress", body="Разбираюсь")
    seen, (item,) = await _attention(), (await board_view(utc_naive_now())).items
    assert seen.state == "waiting"  # the watchdogs do not take it for a block of the executor
    assert not item.asks_owner and item.waits_for.kind == "agent" and item.question_with == "Duet и Dot"
    # A message that settles nothing does not hide it.
    assert item.state == "blocked" and item.state_label == "ждёт Duet и Dot, вопрос открыт 2 ч"
    assert attention_dict(seen)["state"] == "blocked" and stuck.bucket(NS(row=(await _all(RoomTaskRow))[0], attention=seen), {}, utc_naive_now()) == "blocked"


@pytest.mark.parametrize("work", [False, True])
async def test_a_delivery_refused_before_the_deploy_is_repeated(sqlite_db, monkeypatch, work):
    """The question has a claim and no mark of the new rules."""
    qid = await _ask(**({"refs": [{"kind": "jira", "ref": "X-1"}]} if work else {}))
    async with get_session() as db:
        db.add(Item(kind=pm_engine.DELIVERY, id=str(qid), body={
            "room": R, "task_id": T, "state": "rejected", "attempts": 1, "retry_at": "2020-01-01T00:00:00"}))
    assert await _sent() is not work and not await _sent() and await _asked() == []


async def test_a_failed_question_does_not_hold_the_others(sqlite_db, monkeypatch):
    bad = await _ask()
    async with get_session() as db:
        db.add(second := Question(room=R, task_id=T, asked_by="claude", question="Какой часовой пояс?", status="open"))
        await db.flush()
        good = second.qid
    real = question_handoff.pass_on

    async def broken(db, question, to):
        if question.qid == bad:
            raise RuntimeError
        await real(db, question, to)

    monkeypatch.setattr(question_handoff, "pass_on", broken)
    assert not await _sent()
    assert {m.message_id for m in await _all(RoomMessageRow) if m.from_agent == "pm"} == {
        pm_engine.request_id(good, name) for name in ("dot", "claude-duet")}


@pytest.mark.parametrize("repeat", [False, True])
async def test_a_taken_message_name_does_not_stop_the_handover(sqlite_db, monkeypatch, repeat):
    qid = await _ask()
    taken = pm_engine.request_id(qid, "dot", repeat=repeat)
    await messages.post_message(room=R, message_id=taken, from_agent="codex", body="x")
    if repeat:
        await _mark(qid, "private", until="2020-01-01T00:00:00")
    assert not await _sent()
    assert await _asked() == [("claude-duet", repeat)] and (await _attention()).question_with == "Duet и Dot"


async def test_a_question_dot_only_wrote_about_can_be_closed_and_the_card_taken(sqlite_db):
    """The lease of the author is over, the first message of DOT settled nothing."""
    qid = await _ask("Закрываем карточку или доделываем?")
    assert not await _sent()
    await _reply(qid, status="info", body="Доделываем")
    with pytest.raises(TaskBusy, match="owner_question"):
        await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=600)
    seat = SEAT.set({"session": "DOT", "instance": "i"})
    try:
        await agent_answer.submit(R, T, qid, "Доделываем", "dot")
    finally:
        SEAT.reset(seat)
    assert (await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=600))["status"] == "in_progress"


async def test_the_request_names_the_reply_that_closes_the_question(sqlite_db):
    qid = await _ask()
    assert not await _sent()
    bodies = [m.body for m in await _all(RoomMessageRow) if m.from_agent == "pm"]
    assert len(bodies) == 2
    for body in bodies:
        assert f"№{qid}" in body and "status=done и своим instance" in body and "status=blocked" in body
        assert "pult_call" not in body and "Какой формат" not in body


async def test_a_voice_confirmation_does_not_wait_for_the_dashboard(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask()
    async with get_session() as db:
        (await db.get(Question, qid)).asked_by = hold.AGENT
    assert (await _attention()).state == "needs_owner" and await _sent() and await _asked() == []


async def test_the_owner_gets_a_confirmed_question_once_with_the_reason(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask()
    await _mark(qid, "private", until=pm_engine.private_until(utc_naive_now()))
    await _reply(qid, body="Две цели спорят, выбрать может только он")
    send = AsyncMock(return_value=5)
    assert await bot.send_next(send, 7, 8) and not await bot.send_next(send, 7, 8)
    text = send.await_args.args[1]
    assert "DOT: нужно ваше решение. Две цели спорят" in text and "Какой формат даты?" in text
    assert "минут" not in text and "не закрыли" not in text


@pytest.mark.parametrize("asker,reply", [
    ("claude", {"status": "info"}), ("claude", {"status": "in_progress"}), ("claude", {"agent": "codex"}),
    ("claude", {"body": ""}), ("claude", {"body": " \n\t\u00a0"}), ("claude", {"to": "pm-question-1-claude-duet"}),
    ("claude", {"to": "task-q-1"}), ("claude", {"session": None}), ("claude", {"session": "SintOS"}), ("claude", {"to": "pm-question-99-dot"}),
    ("dot", {}), ("claude-duet", {"agent": "claude-duet"})])
async def test_only_an_explicit_reply_of_the_other_curator_confirms(sqlite_db, monkeypatch, asker, reply):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask()
    async with get_session() as db:
        (await db.get(Question, qid)).asked_by = asker
    await _mark(qid, "private", until="2020-01-01T00:00:00")
    await _reply(qid, **reply)
    assert not await _sent() and (await _attention()).question_with == "Duet и Dot"
    if asker != "claude":  # the other one can
        await _reply(qid, "claude-duet" if asker == "dot" else "dot")
        assert await _sent()


async def test_with_on_a_passed_question_goes_at_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    await _mark(await _ask(), "owner")
    assert await _sent()


async def test_with_on_the_owner_still_gets_one_reminder_after_a_day(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await _ask(project="muai")
    await _mark(qid, "private", until=pm_engine.private_until(utc_naive_now()))
    await _old(qid, 25 * 60)
    assert not await _sent()  # Duet and DOT have it, the owner was not asked yet
    await _reply(qid)
    assert await _sent() and not await _sent()  # he has just got it
    async with get_session() as db:
        receipt = await db.get(Item, (pm_engine.DELIVERY, str(qid)))
        receipt.body = {**receipt.body, "at": "2000-01-01T00:00:00"}
    assert await _sent(6) and not await _sent()
