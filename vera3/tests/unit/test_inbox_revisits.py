"""Separate reviews, never bulk answers. All tests use local rows and a fake dispatcher."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import clarifications, rapid, revisit_match, revisits
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    owner_answer,
    request_clarification,
)
from vera_shared.room import tasks
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.timeutil import utc_naive_now

TEXT = "Это просто напоминание. Пересмотри, пожалуйста, остальные похожие вопросы."
QUESTION = "Подтвердить перенос занятия?"
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("text", "yes"), [
    (TEXT, True), ("Похожие тоже перепроверь", True), ("Пересмотри и однотипные", True),
    ("Такие же обращения разбери заново", True), ("Проверь аналогичные сообщения", True),
    ("Не надо пересматривать похожие вопросы", False), ("Похожие вопросы не трогай", False),
    ("Не пересмотри похожие", False), ("Такие же не проверяй", False),
    ("Это похожие случаи", False), ("Он пишет «пересмотри похожие»", False),
    ("Проверь это письмо. Есть похожее?", False), ("Пересмотри только этот вопрос", False),
])
async def test_explicit_intent(text, yes):
    assert revisit_match.intent(text) is yes


async def _seed(index, *, project="personal", thread=51, question=QUESTION, chat=17):
    now = utc_naive_now()
    async with get_session() as db:
        event = EventRow(source="telegram", source_event_id=f"msg-{index}", received_at=now, occurred_at=now,
                         metadata_={"chat_id": chat, "message_thread_id": thread}, project=project,
                         content_text="Перенос занятия в пятницу, группа 17", triage_status="done",
                         triage_metadata={"needs_action": True})
        db.add(event)
        await db.flush()
        ident = event.id
        assert await request_clarification(db, ident, question, project=project)
        db.add(Item(kind="inbox_receipt", id=str(ident), body={"id": str(ident), "project": project,
               "decision": "memory", "review": True, "clarification": True}))
    return ident


async def _ticket(ident):
    async with get_session() as db:
        db.add(Item(kind="inbox", id="config", body={"enabled": True, "fast_dispatch": True}))
        item = await db.get(Item, ("inbox_job", str(ident)))
        item.body = {**item.body, "fence": "test"}
        return dict(item.body)


async def test_context_and_owner_protection(sqlite_db):
    source = await _seed(1)
    target = await _seed(2)
    different = [await _seed(3, project="family"), await _seed(4, thread=52), await _seed(5, chat=18),
                 await _seed(6, question="Нужно ли оплачивать счёт?"), await _seed(7, project="sim")]
    held = await _seed(8)
    await tasks.open_task(room="main", task_id="deferred", title="Test", paths=None, agent="dot",
                          refs=[{"kind": "event", "ref": str(held)}])
    await snooze_by_owner(room="main", task_id="deferred", reason="wait", span=timedelta(hours=2))
    response = await clarifications.answer(source, {"answer": TEXT})
    assert response == {"accepted": True, "revisit_requested": True, "revisiting": 1}
    assert not (await clarifications.answer(source, {"answer": TEXT}))["accepted"]
    assert await owner_answer(source) == TEXT
    assert not await owner_answer(target)
    async with get_session() as db:
        for excluded in [held, *different]:
            assert not await db.get(Item, ("inbox_job", str(excluded)))
    assert any(r["event_id"] == str(target) and r["revisiting"] for r in await clarifications.pending())


@pytest.mark.parametrize("action", ["memory", "ask", "tech"])
async def test_separate_verdict(sqlite_db, action):
    source, target = await _seed(1), await _seed(2)
    assert (await clarifications.answer(source, {"answer": TEXT}))["revisiting"] == 1
    ticket = await _ticket(target)
    seen = []

    async def decide(row, budget):
        assert row["id"] == target and not row.get("owner_answer")
        seen.append(row["_related_example"]["example"])
        return {"route": action, "confidence": 0.96, "project": "personal", "review": action == "ask"}

    await rapid.process_event(ticket, agent=decide)
    await rapid.process_event(ticket, agent=decide)
    assert seen == [TEXT]
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(target)))
        assert item.body["status"] == ("resolved" if action == "memory" else "open")
        assert "answer" not in item.body
        assert "revisit" not in (await db.get(Item, ("inbox_job", str(target)))).body
        assert not (await db.get(Item, ("inbox_receipt", str(target)))).body.get("task_id")


async def test_owner_reply_wins_race(sqlite_db):
    source, target = await _seed(1), await _seed(2)
    assert (await clarifications.answer(source, {"answer": "нет", "revisit": True}))["revisiting"] == 1
    ticket = await _ticket(target)

    async def decide(row, budget):
        await clarifications.answer(target, {"answer": "Ответ именно на этот вопрос"})
        return {"route": "memory", "confidence": 0.99, "project": "personal"}

    await rapid.process_event(ticket, agent=decide)
    assert await owner_answer(target) == "Ответ именно на этот вопрос"
    async with get_session() as db:
        job = await db.get(Item, ("inbox_job", str(target)))
        assert job.body["clarification"] and "revisit" not in job.body

async def test_other_owner_channel_and_deduplication(sqlite_db):
    source, target = await _seed(1), await _seed(2)
    async with get_session() as db:
        assert await answer_clarification(db, source, TEXT)
    ticket = await _ticket(source)
    await revisits.resume_answer(ticket)
    await revisits.resume_answer(ticket)
    async with get_session() as db:
        assert (await db.get(Item, (KIND, str(source)))).body["revisiting"] == 1
        marker = (await db.get(Item, ("inbox_job", str(target)))).body["revisit"]
        assert marker["source"] == source and TEXT not in repr(marker)


async def test_negative_overrides_box_and_changed_context_does_not_replay(sqlite_db):
    source, target = await _seed(1), await _seed(2)
    result = await clarifications.answer(source, {"answer": "Не надо, пожалуйста, пересмотреть похожие",
                                                  "revisit": True})
    assert result == {"accepted": True}
    assert not await owner_answer(target)
    next_source = await _seed(3)
    assert (await clarifications.answer(next_source, {"answer": TEXT}))["revisiting"] == 1
    ticket = await _ticket(target)
    async with get_session() as db:
        (await db.get(EventRow, target)).project = "family"

    async def unexpected(*args):
        pytest.fail("The new project must not see any example")

    await rapid.process_event(ticket, agent=unexpected)
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(target)))
        assert item.body["status"] == "open" and item.body["revisit"]["state"] == "skipped"


async def test_revisit_does_not_silently_drop_the_tail(sqlite_db):
    source = await _seed(0)
    for i in range(1, 23):
        await _seed(i)
    result = await clarifications.answer(source, {"answer": "Есть такие же однотипные вопросы и их надо пересмотреть"})
    assert result["revisiting"] == 22


async def test_unassigned_questions_stay_in_the_same_verified_thread(sqlite_db):
    source = await _seed(0, project="unknown")
    await _seed(1, project="unknown")
    await _seed(2, project="unknown", thread=301)
    await _seed(3, project="family")
    result = await clarifications.answer(source, {"answer": TEXT})
    assert result["revisiting"] == 1
