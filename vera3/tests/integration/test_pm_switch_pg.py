"""PM_ENGINE on Postgres: only the PM role advances briefs, with mode-safe writes."""
from __future__ import annotations

import asyncio
import json
import os
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

# The dashboard reads them on import. The same values as in tests/unit/conftest.py.
for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)

from bot_telegram import office_questions as bot
from dashboard.console import (
    office_pm,
    pm_brief,
    pm_role,
    pm_server_role,
    studio_broker,
)
from dashboard.console.department import role_worker, roles, sending, store, worker
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st
from sqlalchemy import func, select
from vera_shared.db.engine import close_engine, get_engine, get_session, init_engine
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine
from vera_shared.room import messages, questions, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not URL, reason="requires local PostgreSQL test database")]
BRIEF = json.dumps({**dict.fromkeys(pm_brief.FIELDS, "Проверить пульт"), "complexity": "standard", "model": "sonnet",
                    "qa_required": True, "decision_reason": "Обычная доработка",
                    "work_estimate": {"hours": 2.5, "reason": "Доработка и проверка"}})
RULES = "Справка PM: Берите ДД.ММ"
WORK = json.dumps({"kind": "fact", "fact": next(iter(pm_role.facts_of(RULES)))})

MODE: ContextVar[str] = ContextVar("pm_mode", default="on")  # one value per task, as in two processes


async def _as(mode: str, step):
    MODE.set(mode)
    return await step()


@pytest_asyncio.fixture
async def pg(monkeypatch, pg_schema_reset):
    await close_engine()
    engine = await init_engine(URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(pm_server_role.ROLE)
    monkeypatch.setattr(office_pm, "_policy", AsyncMock(return_value=SimpleNamespace(
        allowed=True, prompt="Правила", project_rules=RULES, receipt={"version": 1})))
    monkeypatch.setattr(studio_broker, "queue_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(studio_broker, "post_job", AsyncMock(return_value={"job_id": 1}))
    yield
    await close_engine()


async def _order() -> None:
    async with st.atomic():
        await office_pm.enqueue(task_id="c", project="muai", title="Пульт", goal="Добавить поле", trusted=True)


async def test_pm_skips_locked_room_order_and_returns_after_commit(pg, monkeypatch):
    from dashboard.console import pm_brief_role, pm_first_pass

    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setenv("OFFICE_AUTO_PICKUP", "on")
    async with get_session() as db:
        for key in ("locked", "free"):
            db.add(RoomTaskRow(room="main", task_id=key, created_by="codex", status="open",
                               title="Исправить панель отчёта", project="muai", auto_pickup=True,
                               next_action="Добавить поле"))
    assert set(await pm_first_pass.start(utc_naive_now())) == {"locked", "free"}
    async with get_session() as writer:
        locked = await writer.get(RoomTaskRow, ("main", "locked"), with_for_update=True)
        locked.next_action = "Проверить поле после редактирования"
        # Real concurrent transactions: the second order must enter Studio before writer commits.
        await asyncio.wait_for(pm_brief_role.intake(), timeout=5)
        assert not (await st.require(office_pm.KIND, "locked")).get("engine")
        other = (await st.require(office_pm.KIND, "free"))["engine"]
    await pm_brief_role.intake()
    await pm_brief_role.intake()
    final = await st.require(office_pm.KIND, "locked")
    assert final["goal"] == "Проверить поле после редактирования"
    assert final["engine"] != other and (await st.require(office_pm.KIND, "free"))["engine"] == other
    assert len(await store.rows()) == 2


async def _count(table) -> int:
    async with get_session() as db:
        return await db.scalar(select(func.count()).select_from(table))


async def test_ready_brief_survives_until_delivery_has_a_route(pg, monkeypatch):
    from vera_shared.inbox import event_repo as inbox_repo
    from vera_shared.inbox.delivery import delivery, selection

    migration = Path(__file__).resolve().parents[2] / "infra/migrations/087_inbox_dispatch.sql"
    async with get_engine().connect() as conn:
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute(migration.read_text(encoding="utf8"))
    await st.put("inbox", "config", {"enabled": True, "fast_dispatch": True})
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    routes = AsyncMock(return_value={})
    monkeypatch.setattr(selection, "pm_routes", routes)
    await _order()
    await st.put(inbox_repo.RECEIPT, "c", {"task_id": "c", "reason": "Готовится ТЗ PM", "pm_preparing": True})
    await worker.tick(schedule=False)
    event, = await store.rows()
    await role_worker._finish(event, await pm_server_role.apply(event, roles.Answer(BRIEF, {})))
    waiting = await st.require(office_pm.KIND, "c")
    assert waiting["stage"] == office_pm.CHOOSING
    assert (await st.require(inbox_repo.RECEIPT, "c"))["reason"] == waiting["reason"]

    async def advance(now):
        async with get_session() as db:
            task = await db.get(RoomTaskRow, ("main", "c"), with_for_update=True)
            ticket = (await db.scalars(select(ConsoleStudioItemRow).where(
                ConsoleStudioItemRow.kind == "inbox_delivery"))).one()
            assert ticket.body["task"] == task.task_id
            await delivery._advance(db, ticket, task, now)
            return ticket.body["state"], task.responsible

    now = utc_naive_now()
    assert (await advance(now))[0] == "waiting_model"
    assert await _count(RoomMessageRow) == 0
    instance = await register_instance(principal="dot", label="Panel", session="Panel")
    route = selection._Route("dot", "claude-sonnet-5-5",
                             instance_id=instance["instance_id"], epoch=instance["epoch"])
    routes.return_value = {"Panel": route}
    why = selection.route_reason(route)
    assert await asyncio.gather(*(advance(now + timedelta(seconds=20)) for _ in range(2))) == [
        ("sent", "Panel"), ("sent", "Panel")]
    issued = await st.require(office_pm.KIND, "c")
    assert issued["stage"] == office_pm.ISSUED and issued["reason"] == office_pm.ISSUED + " · " + why
    receipt = await st.require(inbox_repo.RECEIPT, "c")
    assert receipt["reason"] == "Прямое поручение · ТЗ готово" and not receipt["pm_preparing"]
    assert await advance(now + timedelta(seconds=21)) == ("sent", "Panel")
    assert await st.require(office_pm.KIND, "c") == issued
    assert await st.require(inbox_repo.RECEIPT, "c") == receipt
    assert await _count(RoomTaskRow) == await _count(RoomMessageRow) == 1
    async with get_session() as db:
        events = list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == "c", RoomTaskEventRow.text == why)))
        assert len(events) == 1 and events[0].data["executor_model"] == route.model


async def _behind_the_lock(*steps):
    """Start the steps together while another connection holds the Studio lock, then let them race."""
    async with get_session() as other:
        await repo.lock_all(other)
        running = [asyncio.create_task(step) for step in steps]
        await asyncio.sleep(0.3)
        assert not any(task.done() for task in running)
    return await asyncio.gather(*running)


@pytest.mark.parametrize("drain_first", [False, True])
async def test_on_and_drain_share_one_brief_turn(pg, monkeypatch, drain_first):
    await _order()
    monkeypatch.setattr(pm_engine, "_mode", MODE.get)
    steps = [_as("on", pm_server_role.intake), _as("drain", pm_server_role.intake)]
    await _behind_the_lock(*(reversed(steps) if drain_first else steps))
    row = await st.require(office_pm.KIND, "c")
    event, = await store.rows()
    assert row["state"] == "queued" and row["engine"] == event["id"]
    assert event["data"]["payload"]["task_id"] == "c"


async def test_a_late_apply_is_refused_after_off_and_accepted_in_drain(pg, monkeypatch):
    await _order()
    await worker.tick(schedule=False)
    event, = await store.rows()
    assert event["state"] == "running"
    late = await pm_server_role.apply(event, roles.Answer(BRIEF, {}))
    monkeypatch.setenv("PM_ENGINE", "off")
    with pytest.raises(sending.Superseded):
        await role_worker._finish(event, late)
    assert await _count(RoomTaskRow) == 0 and (await store.require(event["id"]))["state"] == "running"
    monkeypatch.setenv("PM_ENGINE", "drain")
    await role_worker._finish(event, late)
    assert await _count(RoomTaskRow) == 1 and (await st.require(office_pm.KIND, "c"))["state"] == "ready"


@pytest.mark.parametrize("mode", ["off", "drain"])
async def test_an_abandoned_legacy_brief_stays_queued_until_on(pg, monkeypatch, mode):
    await _order()
    async with st.atomic():
        row = await st.require(office_pm.KIND, "c")
        await st.put(office_pm.KIND, "c", {**row, "state": "running", "attempts": 1,
                                          "broker_key": "office-pm-v3-legacy", "broker_job": 42, "until": ""})
    monkeypatch.setenv("PM_ENGINE", mode)
    await worker.tick(schedule=False)
    assert await store.rows() == []
    assert await _count(RoomTaskRow) == 0
    studio_broker.post_job.assert_not_awaited()

    monkeypatch.setenv("PM_ENGINE", "on")
    await pm_server_role.intake()
    event, = await store.rows()
    row = await st.require(office_pm.KIND, "c")
    assert row["state"] == "queued" and row["engine"] == event["id"]
    assert event["data"]["payload"]["task_id"] == "c"
    studio_broker.post_job.assert_not_awaited()


async def test_a_question_moves_once_from_pm_to_the_curators_and_then_to_the_owner(pg, monkeypatch):
    claim = await tasks.claim(room="main", task_id="t", agent="claude", title="Отчёт", lease_seconds=600)
    asked = await questions.ask(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"],
                                question="Какой формат даты взять в отчёте?")
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).project = "muai"
    await worker.tick(schedule=False)
    event, = await store.rows()
    late = await pm_server_role.apply(event, roles.Answer(WORK, {}))
    monkeypatch.setenv("PM_ENGINE", "off")
    send = AsyncMock(return_value=5)
    assert not await bot.send_next(send, 7, 8)
    async with get_session() as db:
        (await db.get(RoomTaskQuestionRow, asked["qid"])).asked_at = utc_naive_now() - timedelta(minutes=4)
    # Two bots at once: the lock lets only one hand the question over, and nobody writes to the owner.
    assert await asyncio.gather(bot.send_next(send, 7, 8), bot.send_next(send, 7, 8)) == [False, False]
    async with get_session() as db:
        sent = [m.to_agent for m in await db.scalars(select(RoomMessageRow)) if m.from_agent == "pm"]
    assert sorted(sent) == ["claude-duet", "dot"] and not send.await_count
    await messages.post_message(room="main", message_id="blank", from_agent="dot", task_id="t", status="blocked",
                                from_session="DOT", in_reply_to=pm_engine.request_id(asked["qid"], "dot"), body=" \n\t")
    assert not await bot.send_next(send, 7, 8)  # no reason, no confirmation
    await messages.post_message(room="main", message_id="c", from_agent="dot", task_id="t", status="blocked",
                                from_session="DOT", in_reply_to=pm_engine.request_id(asked["qid"], "dot"), body="Решает только он")
    assert await bot.send_next(send, 7, 8)
    monkeypatch.setenv("PM_ENGINE", "on")
    await role_worker._finish(event, late)
    assert await _count(RoomTaskAnswerRow) == 0 and await st.find(pm_engine.DELIVERY, str(asked["qid"]))


@pytest.mark.parametrize("text,to_owner", [("Удалить старую базу?", True), ("Оплатить счёт за хостинг?", False), ("Закрываем карточку?", False)])
async def test_with_off_two_bots_route_a_new_question_once(pg, monkeypatch, text, to_owner):
    monkeypatch.setenv("PM_ENGINE", "off")
    claim = await tasks.claim(room="main", task_id="t", agent="claude", title="Отчёт", lease_seconds=600)
    await questions.ask(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"], question=text)
    send = AsyncMock(return_value=5)
    await asyncio.gather(bot.send_next(send, 7, 8), bot.send_next(send, 7, 8))
    await bot.send_next(send, 7, 8)
    async with get_session() as db:
        sent = [m.to_agent for m in await db.scalars(select(RoomMessageRow)) if m.from_agent == "pm"]
        (await db.get(RoomTaskRow, ("main", "t"))).refs = [{"kind": "jira", "ref": "X-1"}]
    await questions.ask(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"],
                        question="Удалить второй архив?")
    assert not await bot.send_next(send, 7, 8)  # the card is now in the work contour
    assert send.await_count == to_owner and sorted(sent) == ([] if to_owner else ["claude-duet", "dot"])


@pytest.mark.parametrize("estimate", [None, "absent", {"hours": 2.5, "reason": "Тесты"}])
async def test_a_stuck_card_gets_one_fallback_estimate(pg, estimate):
    body = {"id": "stuck", "state": "ready", "stage": office_pm.ISSUED, "complexity": "complex", "work_estimate": estimate}
    if estimate == "absent":
        del body["work_estimate"]
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="stuck", title="Очередь", created_by="office_dashboard",
                           status="open", auto_pickup=True))
    await st.put(office_pm.KIND, "stuck", body)
    await asyncio.gather(office_pm.restore_estimates(), office_pm.restore_estimates())
    missing = not isinstance(estimate, dict)
    saved = (await st.require(office_pm.KIND, "stuck"))["work_estimate"]
    assert saved["hours"] == (pm_brief.FALLBACK_HOURS["complex"] if missing else 2.5)
    async with get_session() as db:
        assert await db.scalar(select(func.count()).select_from(RoomTaskEventRow)) == int(missing)
