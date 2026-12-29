"""Вопрос до создания задачи и точный сигнал для владельца."""
# ruff: noqa: F811
from datetime import timedelta

import pytest
from console_kit import client, console_app, seed_tasks
from test_console_browser import chromium, open_console, served, view  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND, read_answer, request_clarification
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _question(delivery):
    now = utc_naive_now()
    async with get_session() as db:
        event = EventRow(source="gmail", source_event_id="fixture", metadata_={}, received_at=now, occurred_at=now)
        db.add(event)
        await db.flush()
        ident = event.id
        assert await request_clarification(db, ident, "Для какого проекта?")
        row = await db.get(Item, (KIND, str(ident)))
        row.body = {**row.body, "delivery": delivery}
    return ident


@pytest.mark.parametrize("delivery", ["manual", "unknown", "sending"])
async def test_clarification_replay_and_access(sqlite_db, delivery):
    app = console_app()
    ident = await _question(delivery)
    path = f"/console/api/inbox/{ident}/clarification"
    async with client(app, signed_in=False) as api:
        assert (await api.post(path, json={"answer": "x"})).status_code == 401
    async with client(app) as api:
        assert (await api.post(path, headers={"origin": "https://invalid.test"}, json={"answer": "x"})).status_code == 403
        assert (await api.post(path, json={"answer": " "})).status_code == 422
        page = (await api.get("/console/api/inbox?decision=open")).json()
        assert page["clarifications"][0]["delivery"] == delivery
        assert (await api.post(path, json={"answer": "Проект А"})).json() == {"accepted": True}
        assert (await api.post(path, json={"answer": "Проект Б"})).json() == {"accepted": False}
        assert (await read_answer(ident))["owner_answer"] == "Проект А"
        assert not (await api.get("/console/api/inbox")).json()["clarifications"]


async def test_task_signals_in_inbox(sqlite_db):
    await seed_tasks()
    await snooze_by_owner(room="main", task_id="T-held", reason="позже", span=timedelta(hours=2))
    async with client(console_app()) as api:
        data = (await api.get("/console/api/inbox?decision=open")).json()
        held = next(row["task"] for row in data["items"] if row["task"]["task_id"] == "T-held")
        assert held["owner_signal"] == "question"
        assert held["snoozed_until"]


async def test_inbox_answer_browser(chromium, served):
    ident = await _question("manual")
    await snooze_by_owner(room="main", task_id="T-free", reason="позже")
    page, problems = await open_console(chromium, served, 375)
    try:
        await page.route("**/api/inbox/recovery**", lambda route: route.fulfill(json={"items": [], "more": False}))
        await page.route("**/api/studio/pm-preparations", lambda route: route.fulfill(
            json={"items": [{"title": "Сборка", "status": "queued"},
                            {"title": "Отчёт", "status": "failed", "reason": "Лимит"}]}))
        await page.evaluate("id => location.hash='inbox:'+id", str(ident))
        panel = view(page, "inbox")
        await panel.get_by_text("PM готовит ТЗ · Сборка").wait_for()
        await panel.get_by_text("ТЗ не готово, Дуэт и DOT уже знают · Отчёт · Лимит").wait_for()
        await panel.get_by_label("Ответ диспетчеру").wait_for(state="visible")
        await panel.get_by_role("button", name="Ждут решения · 1", exact=True).wait_for()
        message = panel.locator(f'[data-id="{ident}"]')
        await message.locator(".inbox-stage", has_text="? Нужен ваш ответ").wait_for()
        assert await panel.locator(".inbox-item").count() == 1
        await panel.get_by_label("Ответ диспетчеру").fill("Проект А")
        await panel.get_by_text("Ответить в Пульте").click()
        await panel.get_by_label("Ответ диспетчеру").wait_for(state="detached")
        assert (await read_answer(ident))["owner_answer"] == "Проект А"
        await message.wait_for(state="detached")
        await page.evaluate("location.hash='tasks'")
        board = view(page, "tasks")
        await board.locator('[data-task="T-free"] .klast[data-kind=pause]').wait_for()
        await board.locator('[data-task="T-held"] .klast[data-kind=owner]', has_text="ответа Дмитрия").wait_for()
        assert not problems
    finally:
        await page.context.close()


async def test_question_groups_respect_context():
    from dashboard.console.inbox.question_groups import _signal_group
    from vera_shared.inbox.policy import QUESTION

    body = {"question": QUESTION}
    meta = {"chat_id": 7, "message_thread_id": 3}
    event = {"source": "telegram", "account": "one", "meta": meta, "triage": {}, "project": "other"}
    key = _signal_group(body, event)
    assert key and key == _signal_group({**body, "signal_group": "old"}, event)
    assert not _signal_group(body, {**event, "receipt": {"evidence": ["event", "content:vera"]}})
    assert not _signal_group(body, {**event, "meta": {}})
    for change in ({"account": "two"}, {"project": "personal"}, {"meta": {**meta, "chat_id": 8}},
                   {"meta": {**meta, "message_thread_id": 4}}, {"meta": {**meta, "sender_id": 6}},
                   {"triage": {"signals": [{"type": "question"}]}}):
        assert key != _signal_group(body, {**event, **change})
    specific = {"question": "Действие?", "signal_group": "test", "project": "office"}
    assert _signal_group(specific, event) != _signal_group({**specific, "project": "vera"}, event)
    assert not _signal_group({"question": "Действие?"}, event)


async def test_grouped_question_hash_and_individual_reply(chromium, served):
    from vera_shared.inbox.policy import QUESTION

    now = utc_naive_now()
    ids = []
    async with get_session() as db:
        for n in range(2):
            event = EventRow(source="telegram", source_event_id=f"fixture-{n}", metadata_={"chat_id": 123},
                             received_at=now, occurred_at=now)
            db.add(event)
            await db.flush()
            assert await request_clarification(db, event.id, QUESTION)
            ids.append(str(event.id))
    page, problems = await open_console(chromium, served, 375)
    try:
        await page.evaluate("id => location.hash='inbox:'+id", ids[1])
        panel = view(page, "inbox")
        group = panel.locator("details[data-group][open]")
        await group.locator(f'[data-event="{ids[1]}"][open] textarea').wait_for(timeout=6000)
        assert await group.locator("a[href^='#event:']").count() == 2
        first = panel.locator(f'[data-event="{ids[0]}"]')
        second = panel.locator(f'[data-event="{ids[1]}"]')
        await first.locator("summary").click()
        await first.locator("textarea").fill("Черновик")
        await second.locator("textarea").fill("Разово проект Вера")
        await second.get_by_text("Ответить в Пульте").click()
        await second.wait_for(state="detached")
        assert await first.locator("textarea").input_value() == "Черновик"
        assert (await read_answer(int(ids[0])))["owner_answer"] is None
        assert (await read_answer(int(ids[1])))["owner_answer"] == "Разово проект Вера"
        assert not problems
    finally:
        await page.context.close()


async def test_answer_otherwise_browser(chromium, served):
    """Ответ агента владелец заменяет кнопкой в карточке и во входящем. У своего ответа кнопки нет."""
    from vera_shared.inbox.clarification import answer_clarification
    from vera_shared.room import questions

    ident = await _question("manual")
    async with get_session() as db:
        assert await answer_clarification(db, ident, "Проект А", by="claude-duet")
    _, asked = await questions.questions_of("main", "T-held")
    await questions.answer(room="main", task_id="T-held", qid=asked["qid"], text="example.org", by="claude-duet")
    page, problems = await open_console(chromium, served, 375, "#task:main:T-held")
    try:
        card = page.locator("[data-card='task:main:T-held']")
        await card.get_by_text("Ответить иначе").click()
        assert await card.get_by_text("Ответить иначе").count() == 1
        await card.get_by_label("Ответ", exact=True).fill("example.com")
        await card.get_by_role("button", name="Заменить ответ").click()
        await card.get_by_text("Ответить иначе").wait_for(state="detached")
        saved = (await questions.questions_of("main", "T-held"))[1]
        assert [(a["by"], a["text"]) for a in saved["answers"]][-1] == ("owner", "example.com")
        await page.evaluate("location.hash='inbox'")
        panel = view(page, "inbox")
        await panel.get_by_role("button", name="Лента", exact=True).click()
        message = panel.locator(f'[data-id="{ident}"]')
        await message.locator("summary").first.click()
        await message.get_by_text("Ответить иначе").click()
        await message.get_by_label("Ответ диспетчеру").fill("Проект Б")
        await message.get_by_role("button", name="Заменить ответ").click()
        await message.get_by_text("Ответить иначе").wait_for(state="detached")
        assert await read_answer(ident) == {"owner_answer": "Проект Б", "answer_agent": None}
        assert not problems
    finally:
        await page.context.close()
