"""Synthetic proposals, isolated Studio DB and a recording Telegram transport."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from bot_telegram import architecture_approval as bot
from dashboard.console.department import plan_runs
from dashboard.console.studio_team import api, engine, scheduler
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import architecture_review as review
from vera_shared.office.architecture_report import PLAN
from vera_shared.office.intake_common import office_room
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio

SAMPLE = {"key": "one-menu-query", "project": "muai", "file": "demo/menu.py", "title": "Загружать меню одним запросом",
              "before": "Экран меню → запрос для каждой категории → 12 ответов",
              "after": "Экран меню → один запрос со всеми категориями → 1 ответ",
              "problem": "Открытие меню задерживается.", "fact": "В тестовой трассе 12 одинаковых чтений.",
              "change": "Прочитать все категории вместе.", "benefit": "На 11 запросов меньше.",
              "risk": "Может измениться порядок категорий.", "estimate": "2 часа",
              "test": "Сравнить порядок и число запросов.", "rollback": "Вернуть прежний запрос.", "related": ""}


async def run(*items: dict, text: str | None = None) -> str:
    key = str(uuid4())
    plan = {"id": PLAN, "rev": 1, "title": "Аудит", "priority": "batch", "enabled": True,
            "steps": [{"read_only": True, "agent": "demo", "prompt": "Обзор"}]}
    await st.put("plan", PLAN, plan)
    row = await engine.enqueue(plan, key, "manual")
    assert "JSON" in row["steps"][0]["prompt"]
    row = await engine.change(row, "running", "Начат", jobs=[42])
    await engine.finish_review(row, text if text is not None else json.dumps(items), [42])
    return key


async def preview(key: str) -> list[str]:
    transport = AsyncMock()
    transport.send_photo.return_value = SimpleNamespace(message_id=17)
    await asyncio.gather(bot.deliver(transport, 41, key), bot.deliver(transport, 41, key))
    transport.send_photo.assert_awaited_once()
    args, kwargs = transport.send_photo.call_args
    assert args[0] == 41 and args[1].data.startswith(b"\x89PNG")
    assert SAMPLE["fact"] in kwargs["caption"]
    buttons = kwargs["reply_markup"].inline_keyboard[0]
    assert [b.text for b in buttons] == ["Одобрить", "Уточнить", "Отклонить"]
    assert all(len(b.callback_data) <= 64 for b in buttons)
    return [b.callback_data for b in buttons]


@pytest.mark.parametrize("department", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_both_result_paths_wait_for_owner(sqlite_db, monkeypatch, department, wrapped):
    key = await run(text="[]")
    row = await engine.change(await st.require("run", key), "running", "Тест", jobs=[42])
    text = json.dumps([SAMPLE])
    if wrapped:
        text = json.dumps({"answer": text})
    if department:
        event = {"state": "done", "answer": text, "jobs": [42]}
        monkeypatch.setattr(plan_runs.store, "require", AsyncMock(return_value=event))
        await plan_runs.follow({**row, "department": "demo"})
    else:
        result = {"status": "done", "text": text, "agent": "demo"}
        monkeypatch.setattr(scheduler.studio_broker, "job_detail", AsyncMock(return_value=result))
        monkeypatch.setattr(scheduler, "save_receipt", AsyncMock())
        await scheduler.poll(row)
    assert (await st.require("run", key))["state"] == "review"
    assert not await st.rows("office_pm")


async def test_empty_broker_answer_finishes_without_delivery(sqlite_db, monkeypatch):
    key = await run(text="[]")
    row = await engine.change(await st.require("run", key), "running", "Тест", jobs=[703900])
    result = {"status": "done", "text": '{"answer":"[]"}', "agent": "demo"}
    monkeypatch.setattr(scheduler.studio_broker, "job_detail", AsyncMock(return_value=result))
    monkeypatch.setattr(scheduler, "save_receipt", AsyncMock())
    await scheduler.poll(row)
    done = await st.require("run", key)
    assert done["state"] == "done" and done["jobs"] == [703900] and done["reviews"] == []
    assert not await review.take(key) and not await st.rows("office_pm")


async def test_invalid_envelopes_and_findings_fail_closed(sqlite_db):
    for payload in ({"answer": []}, {"answer": "[]", "approved": True}, {"answer": "not JSON"},
                    {"answer": '{"answer":"[]"}'}, {"answer": "[{}]"},
                    {"answer": json.dumps([SAMPLE, SAMPLE])}):
        key = await run(text=json.dumps(payload))
        assert (await st.require("run", key))["state"] == "failed"
        assert not await review.take(key)
    assert not await st.rows("office_pm")


async def test_one_intake_only_from_owner_on_original_message(sqlite_db):
    key = await run(SAMPLE)
    assert key in await review.waiting()
    assert not await st.plan_busy(PLAN)
    with pytest.raises(HTTPException):
        await api.decision(key, api.Decision(action="continue", index=0))
    approve, *_ = await preview(key)
    for sender, chat, message in [(42, 41, 17), (41, -3, 17), (41, 41, 18)]:
        assert await bot.press(41, sender, chat, message, approve) == review.CLOSED
    assert await bot.press(41, 41, 41, 17, approve[:-16] + "0"*16) == review.CLOSED
    assert not await st.rows("office_pm")
    replies = await asyncio.gather(*(bot.press(41, 41, 41, 17, approve) for _ in range(3)))
    assert replies.count(review.CLOSED) == 2
    [task] = await st.rows("office_pm")
    assert task["project"] == "muai" and task["state"] == "queued"
    assert task["title"] == SAMPLE["title"] and SAMPLE["fact"] in task["goal"]
    repeated = await run(SAMPLE)
    assert not await review.take(repeated)
    assert len(await st.rows("office_pm")) == 1
    changed = await run(dict(SAMPLE, title="Получить меню целиком"))
    approve, *_ = await preview(changed)
    assert "у PM" in await bot.press(41, 41, 41, 17, approve)
    assert len(await st.rows("office_pm")) == 1


@pytest.mark.parametrize("choice", [1, 2])
async def test_clarify_or_reject_never_implicitly_approves(sqlite_db, choice):
    key = await run(SAMPLE)
    data = await preview(key)
    assert await bot.press(41, 41, 41, 17, data[choice]) != review.CLOSED
    assert await bot.press(41, 41, 41, 17, data[0]) == review.CLOSED
    assert not await st.rows("office_pm")


async def test_unknown_delivery_and_invalid_results(sqlite_db):
    for text in ("not a finding", "[]", "[{}]"):
        assert not await review.take(await run(text=text))
    key = await run(SAMPLE)
    transport = AsyncMock()
    transport.send_photo.side_effect = TimeoutError()
    await bot.deliver(transport, 41, key)
    await bot.deliver(transport, 41, key)
    transport.send_photo.assert_awaited_once()
    assert (await st.require("run", key))["reviews"][0]["status"] == "unknown"
    assert not await st.rows("office_pm")


async def test_new_version_requires_fresh_decision(sqlite_db):
    key = await run(SAMPLE)
    old, *_ = await preview(key)
    new = await run(dict(SAMPLE, estimate="3 часа"))
    assert await bot.press(41, 41, 41, 17, old) == review.CLOSED
    assert not await st.rows("office_pm")
    assert (await review.take(new))[1].estimate == "3 часа"


async def test_existing_paused_task_stays_paused(sqlite_db):
    room = office_room()
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room=room, task_id="demo", project="muai", title=SAMPLE["title"],
                           created_by="office_dashboard"))
        await db.flush()
        await record_event(db, room=room, task_id="demo", agent="owner", kind="paused", data={"by": "owner"})
    approve, *_ = await preview(await run(SAMPLE))
    assert "на паузе" in await bot.press(41, 41, 41, 17, approve)
    assert not await st.rows("office_pm")


async def test_independent_findings_and_expiry(sqlite_db):
    key = await run(SAMPLE, dict(SAMPLE, key="second", title="Другой вопрос"))
    recorder = AsyncMock()
    recorder.send_photo.return_value = SimpleNamespace(message_id=17)
    await bot.deliver(recorder, 41, key)
    reject = recorder.send_photo.call_args.kwargs["reply_markup"].inline_keyboard[0][2].callback_data
    recorder.send_photo.return_value = SimpleNamespace(message_id=18)
    await bot.deliver(recorder, 41, key)
    assert await bot.press(41, 41, 41, 17, reject) == "Отклонено"
    row = await st.require("run", key)
    assert row["state"] == "review"
    assert row["reviews"][1]["status"] == "sent"
    await st.put("run", key, {**row, "at": "2020-01-01T00:00:00+00:00"})
    assert not await review.take(key)
    assert (await st.require("run", key))["state"] == "done"
    assert not await st.rows("office_pm")


async def test_revision_change_invalidates_delivered_preview(sqlite_db):
    key = await run(SAMPLE)
    old, *_ = await preview(key)
    await st.put("plan", PLAN, {"rev": 2})
    assert await bot.press(41, 41, 41, 17, old) == review.CLOSED
    assert not await st.rows("office_pm")
