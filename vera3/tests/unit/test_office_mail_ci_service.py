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

from office_mail_fake import (  # noqa: E402
    MAILBOX,
    PR_URL,
    REPO,
    FakeGithub,
    add_mail,
    run_body,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def github(monkeypatch) -> FakeGithub:
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    ci_service._attempts.clear()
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
    assert "mail-says-this" not in msgs[0].body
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


async def test_rate_limit_keeps_cursor_without_counting_attempts(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[16] = run_body(16)
    event_id = await add_mail(sqlite_db, 16, "g16")
    github.limited = True
    for _ in range(ci_service.MAX_ATTEMPTS + 1):
        assert (await ci_service.run_once(github.transport()))["stopped"] == event_id
    assert await rows(sqlite_db, OfficeMailItemRow) == []
    github.limited = False
    assert (await ci_service.run_once(github.transport()))["notified"] == 1
    cursor = await rows(sqlite_db, OfficeMailCursorRow)
    assert cursor[0].last_event_id == event_id


async def test_unavailable_run_is_skipped_after_bounded_attempts(sqlite_db, github):
    await start(sqlite_db, github)
    github.broken.add(17)
    event_id = await add_mail(sqlite_db, 17, "g17")
    for _ in range(ci_service.MAX_ATTEMPTS - 1):
        assert (await ci_service.run_once(github.transport()))["stopped"] == event_id
    assert (await ci_service.run_once(github.transport()))["ignored"] == 1
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert [(i.key, i.decision, i.reason) for i in items] == [
        (f"ci-unverified:{REPO}:17", "ignored", "run_unavailable")]
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == event_id
    assert await rows(sqlite_db, RoomTaskRow, RoomTaskRow.created_by == "intake") == []


async def test_untrusted_mailbox_is_not_a_signal(sqlite_db, github):
    await start(sqlite_db, github)
    github.runs[18] = run_body(18)
    await add_mail(sqlite_db, 18, "g18", account="stranger@example.com")
    assert await ci_service.run_once(github.transport()) == {"mode": "on"}
    assert github.calls == 0


async def test_unknown_repo_is_checked_before_github_and_cards(sqlite_db, github):
    await start(sqlite_db, github)
    other = "someone/else"
    await tasks.open_task(room="main", task_id="watch-else", agent="acer", title="w",
                          paths=None,
                          refs=[{"kind": "url", "ref": f"https://github.com/{other}/pull/5"}])
    github.runs[19] = {**run_body(19), "pull_requests": [{"number": 5}]}
    event_id = await add_mail(sqlite_db, 19, "g19", repo=other)
    assert (await ci_service.run_once(github.transport()))["ignored"] == 1
    assert github.calls == 0
    assert await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed") == []
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert [(i.key, i.decision, i.reason) for i in items] == [
        (f"ci-repo:{other}:19", "ignored", "unknown_repo")]
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == event_id


async def test_events_query_reads_only_trusted_mailboxes(sqlite_db, github):
    from vera_shared.office.mail_intake import repository
    await add_mail(sqlite_db, 1, "a", account="Stranger@example.com")
    mine = await add_mail(sqlite_db, 2, "b", account=MAILBOX.upper())
    async with sqlite_db() as s:
        assert [r.id for r in await repository.events_after(s, 0, 10, frozenset({MAILBOX}))] \
            == [mine]
        assert await repository.events_after(s, 0, 10, frozenset()) == []


async def test_dry_run_journals_what_it_would_do_and_writes_nothing_else(
        sqlite_db, github, monkeypatch):
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "dry")
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[22] = run_body(22)
    github.runs[23] = {**run_body(23), "pull_requests": [{"number": 7}]}
    await add_mail(sqlite_db, 22, "g22")
    last = await add_mail(sqlite_db, 23, "g23")
    result = await ci_service.run_once(github.transport())
    assert (result["mode"], result["would_notify"], result["would_open_card"]) == ("dry", 1, 1)
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert sorted((i.decision, tuple(i.task_ids)) for i in items) == [
        ("would_notify", ("fix-191",)), ("would_open_card", ("ci-muai-pr7-23",))]
    assert await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed") == []
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []
    assert await rows(sqlite_db, RoomTaskRow, RoomTaskRow.created_by == "intake") == []
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == last


async def test_ordinary_mail_only_moves_cursor(sqlite_db, github):
    await start(sqlite_db, github)
    event_id = await add_mail(sqlite_db, 0, "hi", meta={"from": "a@b", "subject": "hi"},
                              text="hello")
    assert await ci_service.run_once(github.transport()) == {"mode": "on"}
    assert github.calls == 0
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == event_id
