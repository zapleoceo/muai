"""Почтовый диспетчер проверяет сбой, личная лента только привязывает подтверждённую попытку."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import dispatch, feed
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.office.mail_intake import ci_service
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from office_mail_fake import MAILBOX, PR_URL, REPO, SHA, FakeGithub, add_mail, run_body

pytestmark = pytest.mark.asyncio


async def mail(db, tag):
    ident = await add_mail(db, 19, tag)
    async with db() as s:
        row = await s.get(EventRow, ident)
        row.triage_status = "done"
        row.triage_metadata = {"needs_action": False}
    return ident


async def settle(*idents):
    """The live path reads the notice again while its check is not known; the model never sees it."""
    agent = AsyncMock()
    for ident in idents:
        await rapid.process_event(await lease(ident, rechecks=1), agent=agent)
    agent.assert_not_awaited()


async def test_one_wake_for_two_mails_and_telegram_then_new_attempt(sqlite_db, monkeypatch):
    from datetime import timedelta

    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    gh = FakeGithub()
    gh.runs[19] = run_body(19)
    await ci_service.run_once(gh.transport())
    await configure()
    await open_task(room="main", task_id="active-pr", agent="author", title="Fix", paths=None,
                    refs=[{"kind": "url", "ref": PR_URL}])
    async with sqlite_db() as s:
        card = await s.get(RoomTaskRow, ("main", "active-pr"))
        card.status, card.lease_holder, card.holder_session = "in_progress", "dot", "local"
        card.lease_until = utc_naive_now() + timedelta(minutes=5)
    first = await mail(sqlite_db, "one")
    second = await mail(sqlite_db, "two")
    other = event(99)
    other.content_text = f"Run failed https://github.com/{REPO}/actions/runs/19/attempts/1"
    await add(sqlite_db, other)
    await settle(first, second, 99)
    assert (await st.find(repo.RECEIPT, "99"))["decision"] == "pending"
    assert (await ci_service.run_once(gh.transport()))["notified"] == 1
    await repo.pending_ci(first, {"decision": "pending"})
    await settle(first, second, 99)
    await settle(first, second, 99)
    for n in [first, second, 99]:
        receipt = await st.find(repo.RECEIPT, str(n))
        assert receipt["ci_key"] == f"ci:{REPO}:19:1:{SHA}"
        assert receipt["task_ids"] == ["active-pr"]
    data = await feed.inbox("gmail", "action", "", "")
    assert len(data["items"]) == 2 and all(m["task"]["holder"] == "local" for m in data["items"])
    async with sqlite_db() as s:
        [wake] = list(await s.scalars(select(RoomMessageRow)))
        assert wake.to_agent == "dot" and wake.task_id == "active-pr"
    gh.runs[19] = run_body(19, attempt=2)
    third = await mail(sqlite_db, "three")
    assert (await ci_service.run_once(gh.transport()))["notified"] == 1
    await settle(third)
    assert (await st.find(repo.RECEIPT, str(third)))["ci_key"] == f"ci:{REPO}:19:2:{SHA}"
    assert (await st.find(repo.RECEIPT, str(first)))["ci_key"] == f"ci:{REPO}:19:1:{SHA}"
    async with sqlite_db() as s:
        assert (await s.scalars(select(RoomTaskRow))).one().task_id == "active-pr"
        assert len(list(await s.scalars(select(RoomMessageRow)))) == 2
        events = await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "ci_failed"))
        assert sorted(e.data["run_attempt"] for e in events) == [1, 2]


async def test_disabled_intake_never_makes_a_task_or_calls_broker(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "off")
    monkeypatch.delenv("OFFICE_MAIL_ACCOUNTS", raising=False)
    await configure()
    n = await mail(sqlite_db, "disabled")
    other = event(7)
    other.content_text = "CI failed https://github.com/some/foreign/actions/runs/19"
    await add(sqlite_db, other)
    await settle(n, 7)
    assert (await st.find(repo.RECEIPT, str(n)))["decision"] == "memory"
    assert "однозначной" in (await st.find(repo.RECEIPT, "7"))["reason"]
    with pytest.raises(HTTPException):
        await dispatch.enqueue(n)
    assert not (await feed.inbox("gmail", "", "", ""))["items"][0]["can_create"]
    async with sqlite_db() as s:
        assert not list(await s.scalars(select(RoomTaskRow)))
