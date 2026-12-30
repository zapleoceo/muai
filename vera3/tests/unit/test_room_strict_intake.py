"""Strict validation at the Office boundary."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from vera_mcp import room_tools as room
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.room import messages, task_open
from vera_shared.room.task_fields import validate_open_fields
from vera_shared.room.work_request import directed_work

VALID = {"project": "office", "priority": None, "responsible": "editor", "auto_pickup": True,
         "next_action": "Review the draft", "refs": None, "depends_on": None}


@pytest.mark.parametrize(("field", "value"), [
    ("project", None), ("project", "  "), ("responsible", None), ("responsible", "   "),
    ("next_action", None), ("next_action", "   "),
])
def test_missing_fields(field: str, value: object) -> None:
    with pytest.raises(ValueError, match=field):
        validate_open_fields("sample", **{**VALID, field: value})


@pytest.mark.asyncio
async def test_request_needs_card() -> None:
    with pytest.raises(messages.RequestTaskRequired, match="task_id"):
        await messages.post_message(room="test", message_id="work", from_agent="author",
                                    body="Review the draft", status="request")


PREFIXED = "Астра, просьба от команды (16.12): нарисуй пять портретов"
ACTOR = SimpleNamespace(request_context=SimpleNamespace(
    request=SimpleNamespace(scope={"mcp_client": "author"})))


@pytest.mark.asyncio
async def test_open_errors_are_actionable_and_leave_no_task_or_event(sqlite_db) -> None:
    with pytest.raises(ToolError) as caught:
        await room.room_task_open("new", ACTOR)
    for key in ("responsible", "project", "next_action"):
        assert key in str(caught.value)
    for changes in ({"waiting_reason": "wait"}, {"auto_pickup": False, "waiting_reason": " \t"},
                    {"auto_pickup": False, "waiting_reason": "x" * 200_001}):
        with pytest.raises(ToolError, match="waiting_reason"):
            await room.room_task_open("new", ACTOR, **{**VALID, **changes})
    with pytest.raises(ToolError, match="task_id"):
        await room.room_task_open("   ", ACTOR, **VALID)
    assert not (await room.room_tasks())["tasks"]
    assert not (await room.room_task_history("new"))["events"]


@pytest.mark.asyncio
async def test_manual_card_preserves_p0_and_replay_is_read_only(sqlite_db) -> None:
    fields = {**VALID, "priority": 0, "responsible": "  editor ", "auto_pickup": False,
              "waiting_reason": "  Await feedback  "}
    first = await room.room_task_open("manual", ACTOR, **fields)
    replay = await room.room_task_open("manual", ACTOR, priority=3)
    assert first["created"] and not replay["created"]
    card = first["task"]
    assert replay["task"] == card
    assert card["priority"] == 0 and card["responsible"] == "editor"
    assert not card["auto_pickup"] and card["waiting_reason"] == "Await feedback"
    assert (await room.room_task_next(ACTOR))["task"] is None
    assert len((await room.room_task_history("manual"))["events"]) == 1
    another = await room.room_task_open("reason", ACTOR, **{**fields, "auto_pickup": None})
    assert not another["task"]["auto_pickup"]
    ordinary = await room.room_task_open("ordinary", ACTOR, **{**VALID, "auto_pickup": None})
    assert ordinary["task"]["auto_pickup"]


@pytest.mark.parametrize(("to", "body"), [
    ("agent", PREFIXED), (None, PREFIXED),
    ("agent", "Поручение от отдела — подготовь презентацию"),
    ("agent", "Астра, просьба команды: пожалуйста, проверь сборку"),
    ("editor", "Можешь, пожалуйста, проверить карточку?"), (None, "Редактор — прошу проверить макет"),
    ("editor", "Нарисуй портреты для сайта"), ("editor", "Пожалуйста, проверь релиз"),
    ("editor", "Можешь подготовить макет?"), ("editor", "Задача: проверить загрузку"),
    ("editor", "Привет! Нужно обновить список."), ("editor", "Прошу тебя сделать отчёт"),
    (None, "@editor please review the draft"), (None, "Редактор, проверь версию"),
    (None, "Acer_Office: возьми задачу"), ("editor", "Could you please draw a portrait?"),
])
def test_explicit_directives(to: str | None, body: str) -> None:
    assert directed_work(body, to)


@pytest.mark.parametrize("body", [
    "Астра, отчёт команды (16.12): нарисовали пять портретов",
    "Астра, просьба от команды (16.12): уже выполнена",
    "Астра, просьба от команды (16.12): «нарисуй пять портретов»",
    "Цитата: «Астра, просьба от команды (16.12): нарисуй пять портретов»",
    "Вчера писали «Привет! Астра, нарисуй пять портретов». Автор уже получил ответ.",
    "Астра, задача: выполнена", "Цитата: нарисуй пять портретов",
    "Спасибо!", "Получил, беру в работу", "Статус известен?", "Когда будет готово?",
    "Last build completed", "В примере было «проверь файл»", "Я проверил отчёт", "Review complete", "Build failed",
    "Нужно ли дополнительное согласование?", "OFFICE_RUNTIME_V1\n{}",
])
def test_notes_and_status_questions_are_not_assignments(body: str) -> None:
    assert not directed_work(body, "editor")


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body"), [
    ("request", "Проверь отчёт"), ("info", "Проверь отчёт"),
    ("info", PREFIXED), ("question", PREFIXED),
])
async def test_direct_work_requires_existing_local_card_and_notifies_once(
        sqlite_db, monkeypatch, status: str, body: str) -> None:
    monkeypatch.setenv("ROOM_NAMES", "main,other")
    wake, push = AsyncMock(), Mock()
    monkeypatch.setattr(room.room_wake, "bump", wake)
    monkeypatch.setattr(room.room_push, "schedule_push", push)
    await room.room_task_open("example", ACTOR, room="other", **VALID)
    wake.reset_mock()
    push.reset_mock()
    with pytest.raises(ToolError, match="body"):
        await room.room_post("   ", ACTOR)
    params = {"to": "agent", "message_id": "once", "status": status}
    for ident in (None, "  ", "example"):
        with pytest.raises(ToolError, match="task_required"):
            await room.room_post(body, ACTOR, task_id=ident, **params)
    assert not (await room.room_history())["messages"]
    wake.assert_not_awaited()
    push.assert_not_called()
    created = await room.room_task_open("example", ACTOR, **VALID)
    assert created["task"]["priority"] == 2
    wake.reset_mock()
    push.reset_mock()
    first = await room.room_post(body, ACTOR, task_id="example", **params)
    second = await room.room_post(body, ACTOR, task_id="example", **params)
    assert first["message"]["body"] == body and first["message"]["status"] == status
    assert first["message"]["id"] == second["message"]["id"] and second["deduped"]
    wake.assert_awaited_once()
    push.assert_called_once()
    note = await room.room_post("Готово, спасибо", ACTOR, to="editor", in_reply_to="once")
    assert note["message"]["task_id"] is None


@pytest.mark.asyncio
async def test_shared_session_rolls_back_source_card_and_event_then_retries(sqlite_db) -> None:
    args = {"room": "main", "task_id": "issued", "agent": "author"}
    async with get_session() as db:
        with pytest.raises(ValueError, match="responsible"):
            await task_open.open_in_session(db, **args)
    with pytest.raises(RuntimeError, match="source failure"):
        async with get_session() as db:
            first, created = await task_open.open_in_session(db, **args, **VALID)
            again, duplicate = await task_open.open_in_session(db, **args)
            assert created and not duplicate and first == again
            db.add(RoomMessageRow(room="main", message_id="source", from_agent="author",
                                  task_id=first["task_id"], body="synthetic"))
            await db.flush()
            raise RuntimeError("source failure")
    assert not (await room.room_history())["messages"]
    assert not (await room.room_tasks())["tasks"]
    assert not (await room.room_task_history("issued"))["events"]
    async with get_session() as db:
        card, created = await task_open.open_in_session(db, **args, **VALID)
    assert card["task_id"] == "issued" and created
    assert not (await room.room_task_open("issued", ACTOR))["created"]
    assert [e["kind"] for e in (await room.room_task_history("issued"))["events"]] == ["created"]


@pytest.mark.asyncio
async def test_concurrent_open_preserves_winner_and_source_transaction(sqlite_db, monkeypatch) -> None:
    await room.room_task_open("issued", ACTOR, **VALID)
    async with get_session() as db:
        winner = await task_open._locked(db, "main", "issued")
        # Simulate a concurrent insertion between the initial read and the INSERT.
        monkeypatch.setattr(task_open, "_locked", AsyncMock(side_effect=[None, winner]))
        card, created = await task_open.open_in_session(
            db, room="main", task_id="issued", agent="other", **{**VALID, "priority": 0})
        assert not created and card["priority"] == 2 and card["created_by"] == "author"
        db.add(RoomMessageRow(room="main", message_id="source", from_agent="other",
                              task_id=card["task_id"], body="synthetic"))
    assert len((await room.room_history())["messages"]) == 1
    assert len((await room.room_task_history("issued"))["events"]) == 1


@pytest.mark.asyncio
async def test_urgent_intake_notice_request_and_pickup(sqlite_db) -> None:
    await room.room_task_open("ordinary", ACTOR, **VALID)
    notice = await room.room_post("Сбой сервиса. Восстановление начато.", ACTOR, to="editor")
    assert notice["message"]["task_id"] is None
    params = {"to": "editor", "status": "request", "message_id": "incident"}
    with pytest.raises(ToolError, match="room_task_open"):
        await room.room_post("Срочно проверь сервис", ACTOR, **params)
    await room.room_task_open("urgent", ACTOR, **{**VALID, "priority": 0, "next_action": "Check service"})
    await room.room_post("Срочно проверь сервис", ACTOR, task_id="urgent", **params)
    worker = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude"})))
    picked = (await room.room_task_next(worker, session="editor", project="office"))["task"]
    assert (picked["task_id"], picked["priority"], picked["holder_session"]) == ("urgent", 0, "editor")
    assert picked["lease_holder"] == "claude" and picked["fencing_token"] == 1
