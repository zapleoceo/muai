"""Приём CI: падение по проекту IT STEP не заводит карточку, письмо считается обработанным."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import select
from vera_shared.db import models_office_mail  # noqa: F401 — таблицы для create_all
from vera_shared.db.models_office_mail import OfficeMailCursorRow, OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.mail_intake import ci_rules, ci_service

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_mail_fake import (  # noqa: E402
    MAILBOX,
    REPO,
    SHA,
    FakeGithub,
    add_mail,
    run_body,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def github(monkeypatch) -> FakeGithub:
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    monkeypatch.setattr(ci_rules, "project_of", lambda repo: "SinOS")
    ci_service._attempts.clear()
    return FakeGithub()


async def rows(db, model, *where):
    async with db() as s:
        return list((await s.execute(select(model).where(*where))).scalars())


async def test_it_step_failure_is_processed_without_card(sqlite_db, github):
    await add_mail(sqlite_db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    github.runs[31] = run_body(31)
    event_id = await add_mail(sqlite_db, 31, "g31")
    assert await ci_service.run_once(github.transport()) == {"mode": "on", "ignored": 1}
    assert await rows(sqlite_db, RoomTaskRow) == []
    assert await rows(sqlite_db, RoomTaskEventRow) == []
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert [(i.key, i.decision, i.reason, i.task_ids) for i in items] == [
        (f"ci:{REPO}:31:1:{SHA}", "ignored", "jira_only", [])]
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == event_id
    # повтор письма — дубль, карточки по-прежнему нет
    await add_mail(sqlite_db, 31, "g31-copy")
    assert await ci_service.run_once(github.transport()) == {"mode": "on", "duplicate": 1}
    assert await rows(sqlite_db, RoomTaskRow) == []


async def test_dry_run_does_not_promise_it_step_card(sqlite_db, github, monkeypatch):
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "dry")
    await add_mail(sqlite_db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    github.runs[32] = run_body(32)
    await add_mail(sqlite_db, 32, "g32")
    assert await ci_service.run_once(github.transport()) == {"mode": "dry", "ignored": 1}
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert [(i.decision, i.reason) for i in items] == [("ignored", "jira_only")]
