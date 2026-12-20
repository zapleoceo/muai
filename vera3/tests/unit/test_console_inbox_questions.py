"""Вопрос до создания задачи и точный сигнал для владельца."""
# ruff: noqa: F811
from datetime import timedelta

import pytest
from console_kit import client, console_app, seed_tasks
from test_console_browser import chromium, open_console, served, view  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND, owner_answer, request_clarification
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
        assert await owner_answer(ident) == "Проект А"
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
            json={"items": [{"title": "Сборка", "status": "queued"}]}))
        await page.evaluate("id => location.hash='inbox:'+id", str(ident))
        panel = view(page, "inbox")
        await panel.get_by_text("PM готовит ТЗ · Сборка").wait_for()
        await panel.get_by_label("Ответ диспетчеру").wait_for(state="visible")
        await panel.locator('[data-id="office:main:T-free"] .inbox-stage', has_text="◷ Отложено вами").wait_for()
        await panel.locator('[data-id="office:main:T-held"] .inbox-stage', has_text="? Нужен ваш ответ").wait_for()
        await panel.get_by_label("Ответ диспетчеру").fill("Проект А")
        await panel.get_by_text("Ответить в Пульте").click()
        await panel.get_by_label("Ответ диспетчеру").wait_for(state="detached")
        assert await owner_answer(ident) == "Проект А"
        assert not problems
    finally:
        await page.context.close()
