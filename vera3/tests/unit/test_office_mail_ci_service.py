"""Проход приёма CI: курсор, сверка с GitHub, событие держателю, новая карточка, дубли."""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from vera_shared.db import models_office_mail  # noqa: F401 — таблицы для create_all
from vera_shared.db.models_office_mail import OfficeMailCursorRow, OfficeMailItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.mail_intake import ci_service
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_mail_fake import PR_URL, REPO, FakeGithub, add_mail, run_body  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture
def github(monkeypatch) -> FakeGithub:
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    return FakeGithub()


async def start(db, github: FakeGithub) -> None:
    await add_mail(db, 1, "old", meta={"from": "x@y", "subject": "old"})
    assert (await ci_service.run_once(github.transport()))["cursor_initialized"] >= 1


async def card(task_id: str, *, holder: str | None) -> None:
    await tasks.open_task(room="main", task_id=task_id, agent="acer", title="fix",
                          paths=None, refs=[{"kind": "url", "ref": PR_URL}])
    if holder:
        from vera_shared.db.engine import get_session
        async with get_session() as s:
            row = await s.get(RoomTaskRow, ("main", task_id))
            row.status, row.lease_holder, row.fencing_token = "in_progress", holder, 3
            row.lease_until = utc_naive_now() + timedelta(minutes=30)


async def rows(db, model, *where):
    async with db() as s:
        return list((await s.execute(select(model).where(*where))).scalars())


async def test_off_does_nothing(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "off")
    assert await ci_service.run_once() == {"mode": "off"}
    assert await rows(sqlite_db, OfficeMailCursorRow) == []


async def test_first_pass_only_sets_cursor_old_mail_untouched(sqlite_db, github):
    await add_mail(sqlite_db, 10, "g10")
    github.runs[10] = run_body(10)
    await start(sqlite_db, github)
    assert github.calls == 0
    assert await rows(sqlite_db, OfficeMailItemRow) == []


async def test_failure_wakes_live_holder_once_even_from_two_mails(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[11] = run_body(11)
    await add_mail(sqlite_db, 11, "g11a")
    await add_mail(sqlite_db, 11, "g11b")
    result = await ci_service.run_once(github.transport())
    assert (result["notified"], result["duplicate"]) == (1, 1)
    events = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed")
    assert [(e.task_id, e.source_kind, e.fencing_token) for e in events] == [
        ("fix-191", "service", 3)]
    msgs = await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake")
    assert [(m.to_agent, m.task_id, m.status) for m in msgs] == [("claude", "fix-191", "request")]
    assert "test" in msgs[0].body and "/actions/runs/11/attempts/1" in msgs[0].body
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert [(i.key, i.decision, i.task_ids) for i in items] == [
        (f"ci:{REPO}:11:1", "notified", ["fix-191"])]


async def test_no_live_holder_falls_back_to_card_author(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder=None)
    github.runs[12] = run_body(12)
    await add_mail(sqlite_db, 12, "g12")
    await ci_service.run_once(github.transport())
    msgs = await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake")
    assert [m.to_agent for m in msgs] == ["acer"]


async def test_old_red_after_newer_green_does_not_wake(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[13] = run_body(13)
    github.newest = run_body(14, conclusion="success")
    await add_mail(sqlite_db, 13, "g13")
    assert (await ci_service.run_once(github.transport()))["ignored"] == 1
    assert await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed") == []
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert [(i.decision, i.reason) for i in items] == [("ignored", "superseded_by_green")]


async def test_unmatched_failure_opens_a_card_with_refs(sqlite_db, github):
    await start(sqlite_db, github)
    github.runs[15] = run_body(15)
    await add_mail(sqlite_db, 15, "g15")
    assert (await ci_service.run_once(github.transport()))["card_opened"] == 1
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "ci-muai-pr191-15"))
    assert (row.status, row.created_by, row.project) == ("open", "intake", "Vera")
    assert {"kind": "url", "ref": PR_URL} in row.refs
    kinds = [e.kind for e in await rows(sqlite_db, RoomTaskEventRow,
                                        RoomTaskEventRow.task_id == "ci-muai-pr191-15")]
    assert kinds == ["created", "ci_failed"]
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []


async def test_github_outage_keeps_cursor_and_retries(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[16] = run_body(16)
    event_id = await add_mail(sqlite_db, 16, "g16")
    github.status = 403
    assert (await ci_service.run_once(github.transport()))["stopped"] == event_id
    assert await rows(sqlite_db, OfficeMailItemRow) == []
    github.status = 200
    assert (await ci_service.run_once(github.transport()))["notified"] == 1
    cursor = await rows(sqlite_db, OfficeMailCursorRow)
    assert cursor[0].last_event_id == event_id


async def test_ordinary_mail_only_moves_cursor(sqlite_db, github):
    await start(sqlite_db, github)
    event_id = await add_mail(sqlite_db, 0, "hi", meta={"from": "a@b", "subject": "hi"},
                              text="hello")
    assert await ci_service.run_once(github.transport()) == {"mode": "on"}
    assert github.calls == 0
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == event_id
