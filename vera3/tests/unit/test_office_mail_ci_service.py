"""Проход приёма CI: курсор, сверка с GitHub, событие держателю, новая карточка, дубли."""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from dashboard.console.inbox import ci_journal
from sqlalchemy import event, select, update
from vera_shared.db import models_office_mail  # noqa: F401 — таблицы для create_all
from vera_shared.db.engine import get_engine
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_mcp import McpAuditRow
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
    SHA,
    FakeGithub,
    add_mail,
    mail_meta,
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
                          paths=None, refs=[{"kind": "url", "ref": PR_URL}], project="Vera")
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
    first = await add_mail(sqlite_db, 11, "g11a")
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
        (f"ci:{REPO}:11:1:{SHA}", "notified", ["fix-191"])]
    assert items[0].event_id is items[0].source_key is None
    assert items[0].data["ci_facts"]["sha"] == SHA
    async with sqlite_db() as db:
        db.add(McpAuditRow(client="internal/inbox", tool="mark_read", target_kind="gmail_mark_read",
                           target_id=first, args={"result": "marked", "message_id": "private-id",
                                                  "account": "private@example.invalid", "body": "private-body"}))
    result = (await ci_journal.for_receipts({first: items[0].key}))[first]
    assert result["delivery"] == "office_message_recorded" and result["acceptance"] == {"fix-191": "held"}
    assert result["callbacks"] == [{"result": "marked", "tries": 1}]
    assert "private-" not in str(result) and "private@" not in str(result)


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
    assert items[0].task_ids == ["fix-191"]
    assert items[0].data["mark_read_proof"]["green"]["run"] == 14
    assert await rows(sqlite_db, ConsoleStudioItemRow, ConsoleStudioItemRow.kind == "office_pm") == []


@pytest.mark.parametrize("case", ["skipped_hidden_job", "incomplete_count", "second_page_timeout"])
async def test_coverage_includes_hidden_failed_jobs_and_rejects_incomplete_pages(sqlite_db, github, case):
    await start(sqlite_db, github)
    github.runs[13] = run_body(13)
    github.newest = {**run_body(14, "success"), "head_sha": "cd" * 20}
    regular = github.transport()

    def handle(request):
        path = request.url.path
        if not path.endswith("/jobs"):
            return regular.handler(request)
        source = "/runs/13/" in path
        run = github.runs[13] if source else github.newest
        paged = case == "second_page_timeout"
        if paged and request.url.params.get("page") == "2":
            raise httpx.ReadTimeout("synthetic second-page timeout", request=request)
        jobs = [{"id": i + 1, "name": f"job-{i}", "run_id": run["id"], "run_attempt": 1,
                 "head_sha": run["head_sha"], "status": "completed",
                 "conclusion": "failure" if source else "skipped" if i == 50 else "success"}
                for i in range(100 if paged else 51)]
        count = {"skipped_hidden_job": 51, "incomplete_count": 52, "second_page_timeout": 101}[case]
        return httpx.Response(200, json={"total_count": count, "jobs": jobs})

    event_id = await add_mail(sqlite_db, 13, "wide-old-failure")
    callbacks = []
    assert (await ci_service.run_once(httpx.MockTransport(handle), on_bound=callbacks.append))["ignored"] == 1
    item, = await rows(sqlite_db, OfficeMailItemRow)
    assert item.reason == "branch_without_card" and len(item.data["ci_facts"]["jobs"]) == 50
    # No green proof, yet the letter only informs: its mark is asked about at once.
    assert "mark_read_proof" not in item.data and callbacks == [event_id]


@pytest.mark.parametrize("decision", ["notified", "card_opened"])
async def test_unproven_legacy_link_stays_unread_without_repeating_the_assignment(sqlite_db, github, decision):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    old_key = f"ci:{REPO}:13:1"
    async with sqlite_db() as db:
        db.add(OfficeMailItemRow(key=old_key, kind="ci", decision=decision, task_ids=["fix-191"]))
    github.runs[13] = run_body(13)
    copy = await add_mail(sqlite_db, 13, "copy-of-legacy")
    callbacks = []
    assert (await ci_service.run_once(github.transport(), on_bound=callbacks.append))["duplicate"] == 1
    items = {item.key: item for item in await rows(sqlite_db, OfficeMailItemRow)}
    assert items[old_key].decision == decision and items[old_key].data is None
    key = f"{old_key}:{SHA}"
    assert items[key].reason == "legacy_attempt_unproven" and items[key].source_key == old_key
    receipts = await rows(sqlite_db, ConsoleStudioItemRow, ConsoleStudioItemRow.id == str(copy))
    assert receipts[0].body["ci_key"] == key and receipts[0].body["decision"] == "memory"
    assert receipts[0].body["task_ids"] == [] and callbacks == []
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []


@pytest.mark.parametrize("new_status,new_conclusion", [("in_progress", None), ("completed", "failure")])
async def test_new_pending_or_failed_head_does_not_supersede_red(sqlite_db, github, new_status, new_conclusion):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[13] = run_body(13)
    github.newest = {**run_body(14), "head_sha": "de" * 20, "status": new_status, "conclusion": new_conclusion}
    event_id = await add_mail(sqlite_db, 13, "g13")
    callbacks = []
    assert (await ci_service.run_once(github.transport(), on_bound=callbacks.append))["notified"] == 1
    assert callbacks == [event_id]
    item, = await rows(sqlite_db, OfficeMailItemRow)
    assert item.reason == "dispatched" and item.task_ids == ["fix-191"]
    assert "mark_read_proof" not in item.data


async def test_later_copy_of_green_replacement_needs_fresh_proof(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[13] = run_body(13)
    github.newest = {**run_body(14, "success"), "head_sha": "ab" * 20}
    first = await add_mail(sqlite_db, 13, "original")
    callbacks = []
    assert (await ci_service.run_once(github.transport(), on_bound=callbacks.append))["ignored"] == 1
    github.newest = {**run_body(15), "status": "in_progress", "conclusion": None}
    copy = await add_mail(sqlite_db, 13, "copy")
    assert (await ci_service.run_once(github.transport(), on_bound=callbacks.append))["duplicate"] == 1
    assert callbacks == [first]
    item, = await rows(sqlite_db, OfficeMailItemRow)
    assert item.reason == "superseded_by_green"
    receipts = await rows(sqlite_db, ConsoleStudioItemRow, ConsoleStudioItemRow.id == str(copy))
    assert receipts[0].body["ci_reason"] == "copy_not_confirmed"
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []


async def test_unlabelled_workflow_uses_exact_pr_branch_and_not_a_pr_inheriting_the_commit(sqlite_db, github):
    await start(sqlite_db, github)
    await card("original-191", holder="claude")
    await tasks.open_task(
        room="main", task_id="inheriting-192", agent="acer", title="rebased branch", paths=None, project="Vera",
        refs=[{"kind": "url", "ref": f"https://github.com/{REPO}/pull/192"},
              {"kind": "url", "ref": f"https://github.com/{REPO}/commit/{SHA}"}],
    )
    branch = "fix/things"
    green_sha = "cd" * 20
    github.runs[13] = {**run_body(13), "pull_requests": []}
    github.newest = {**run_body(14, "success"), "head_sha": green_sha, "pull_requests": []}
    regular = github.transport()

    def handle(request):
        path = request.url.path
        repo = {"full_name": REPO}
        if path.endswith("/pulls"):
            assert request.url.params["head"] == "zapleoceo:fix/things"
            return httpx.Response(200, json=[
                {"number": 192, "head": {"ref": "another-branch", "repo": repo, "sha": SHA}},
                {"number": 191, "head": {"ref": branch, "repo": repo, "sha": green_sha}},
            ])
        if path.endswith("/pulls/191/commits"):
            return httpx.Response(200, json=[{"sha": SHA}, {"sha": green_sha}])
        return regular.handler(request)

    await add_mail(sqlite_db, 13, "verified-branch")
    assert (await ci_service.run_once(httpx.MockTransport(handle)))["ignored"] == 1
    item, = await rows(sqlite_db, OfficeMailItemRow)
    assert item.task_ids == ["original-191"] and item.data["ci_facts"]["prs"] == [191]


async def test_explicit_attempt_uses_its_own_sha_and_does_not_repeat_same_event(sqlite_db, github):
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[25] = {**run_body(25, attempt=2), "head_sha": "cd" * 20}
    github.attempts[(25, 1)] = run_body(25)
    old_event = await add_mail(sqlite_db, 25, "attempt-1", text=f"https://github.com/{REPO}/actions/runs/25/attempts/1")
    new_event = await add_mail(sqlite_db, 25, "attempt-2", text=f"https://github.com/{REPO}/actions/runs/25/attempts/2")
    callbacks = []
    first = await ci_service.run_once(github.transport(), on_bound=callbacks.append)
    assert first["notified"] == 2 and callbacks == [old_event, new_event]
    await ci_service.run_once(github.transport(), on_bound=callbacks.append)
    assert callbacks == [old_event, new_event]
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert {item.key for item in items} == {f"ci:{REPO}:25:1:{SHA}", f"ci:{REPO}:25:2:{'cd' * 20}"}


def _master(run_id):
    return {**run_body(run_id), "event": "push", "head_branch": "master"}


@pytest.mark.parametrize("repo,branch,event,jobs,expected", [
    ("zapleoceo/sim", "main", "push", (), True),
    ("zapleoceo/sim", "master", "push", (), False),
    ("zapleoceo/veranda_my", "main", "push", (), True),
    (REPO, "feature", "workflow_dispatch", ("deploy",), True),
    (REPO, "feature", "deployment", (), True),
    (REPO, "feature", "pull_request", ("test",), False),
])
async def test_incident_uses_branch_and_actual_deployment(repo, branch, event, jobs, expected):
    from types import SimpleNamespace

    run = SimpleNamespace(repo=repo, head_branch=branch, event=event)
    assert ci_service._incident(ci_service.Verified(run, (), None, jobs)) is expected


@pytest.mark.parametrize("mode", ["on", "dry"])
@pytest.mark.parametrize("event, branch", [("pull_request", "master"), ("push", "feature")])
async def test_unmatched_branch_failure_only_journalled(sqlite_db, github, monkeypatch, mode, event, branch):
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", mode)
    await start(sqlite_db, github)
    github.runs[15] = {**run_body(15), "name": "Deploy", "event": event, "head_branch": branch}
    await add_mail(sqlite_db, 15, "unmatched")
    assert (await ci_service.run_once(github.transport()))["ignored"] == 1
    assert not await rows(sqlite_db, RoomTaskRow)
    assert not await rows(sqlite_db, RoomMessageRow)
    [entry] = await rows(sqlite_db, OfficeMailItemRow)
    assert entry.reason == "branch_without_card"


async def test_unmatched_master_failure_opens_a_card_with_refs(sqlite_db, github):
    await start(sqlite_db, github)
    github.runs[15] = _master(15)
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
        (f"ci-unverified:{REPO}:17:0", "ignored", "run_unavailable")]
    assert items[0].event_id is items[0].source_key is items[0].data is None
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
    assert await ci_service.run_once(github.transport()) == {"mode": "on"}
    assert github.calls == 0
    assert await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed") == []
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []
    assert await rows(sqlite_db, OfficeMailItemRow) == []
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
    github.runs[23] = {**_master(23), "pull_requests": [{"number": 7}]}
    await add_mail(sqlite_db, 22, "g22")
    last = await add_mail(sqlite_db, 23, "g23")
    result = await ci_service.run_once(github.transport())
    assert (result["mode"], result["would_notify"], result["would_open_card"]) == ("dry", 1, 1)
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert all(i.event_id is i.source_key is i.data is None for i in items)
    assert sorted((i.decision, tuple(i.task_ids)) for i in items) == [
        ("would_notify", ("fix-191",)), ("would_open_card", ("ci-muai-pr7-23",))]
    assert await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed") == []
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []
    assert await rows(sqlite_db, RoomTaskRow, RoomTaskRow.created_by == "intake") == []
    assert await rows(sqlite_db, ConsoleStudioItemRow, ConsoleStudioItemRow.kind == "office_pm") == []
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == last


async def test_ordinary_mail_only_moves_cursor(sqlite_db, github):
    await start(sqlite_db, github)
    event_id = await add_mail(sqlite_db, 0, "hi", meta={"from": "a@b", "subject": "hi"},
                              text="hello")
    assert await ci_service.run_once(github.transport()) == {"mode": "on"}
    assert github.calls == 0
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == event_id


async def test_only_allowed_ci_fetches_text(sqlite_db, github):
    await start(sqlite_db, github)
    meta, _ = mail_meta(25)
    await add_mail(sqlite_db, 25, "wrong-box", account="other@example.com")
    await add_mail(sqlite_db, 25, "wrong-sender", meta={**meta, "from": "x@example.com"})
    await add_mail(sqlite_db, 25, "ordinary", meta={**meta, "subject": "hello"})
    await add_mail(sqlite_db, 25, "foreign", repo=f"{REPO}-other")
    accepted = await add_mail(sqlite_db, 25, "allowed", account=MAILBOX.upper())
    github.runs[25] = _master(25)
    engine = get_engine().sync_engine
    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM events" in statement:
            queries.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await ci_service.run_once(github.transport()) == {"mode": "on", "card_opened": 1}
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    (headers, _), (body, params) = queries
    assert headers.count("JSON_EXTRACT") == 2
    assert "events.metadata" not in headers.replace("JSON_EXTRACT(events.metadata,", "")
    assert "content_text" not in headers and "content_extra" not in headers
    assert "source_event_id" not in headers + body
    assert "SELECT events.content_text" in body and accepted in params
    assert "events.id =" in body and "events.account =" in body and "events.source =" in body
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == accepted


async def test_changed_headers_or_source_cannot_fetch_body(sqlite_db, github):
    from vera_shared.db.models import EventRow
    from vera_shared.office.mail_intake import repository

    await start(sqlite_db, github)
    for change in ({"account": "other@example.com"}, {"source": "other"},
                   {"metadata_": mail_meta(26, "someone/else")[0]}):
        event_id = await add_mail(sqlite_db, 26, next(iter(change)))
        async with sqlite_db() as s:
            [mail] = await repository.events_after(s, event_id - 1, 1, frozenset({MAILBOX}))
            row = await s.get(EventRow, event_id)
            for field, value in change.items():
                setattr(row, field, value)
            await s.flush()
            assert await repository.mail_text(s, mail) is None


async def test_replayed_event_is_skipped_but_new_attempt_gets_one_wake(
        sqlite_db, github, monkeypatch):
    await start(sqlite_db, github)
    await card("rerun", holder="claude")
    github.runs[27] = run_body(27)
    await add_mail(sqlite_db, 27, "first")
    stale_batch = await ci_service._batch()
    assert (await ci_service.run_once(github.transport()))["notified"] == 1

    # A concurrent pass already fetched this event but saw a later GitHub attempt.
    github.runs[27] = run_body(27, attempt=2)

    async def replay():
        return stale_batch

    with monkeypatch.context() as patch:
        patch.setattr(ci_service, "_batch", replay)
        assert (await ci_service.run_once(github.transport()))["duplicate"] == 1

    await add_mail(sqlite_db, 27, "second")
    last = await add_mail(sqlite_db, 27, "second-copy")
    assert await ci_service.run_once(github.transport()) == {
        "mode": "on", "notified": 1, "duplicate": 1}
    items = await rows(sqlite_db, OfficeMailItemRow)
    assert sorted(i.key for i in items) == [f"ci:{REPO}:27:1:{SHA}", f"ci:{REPO}:27:2:{SHA}"]
    events = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed")
    assert sorted(e.data["run_attempt"] for e in events) == [1, 2]
    msgs = await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake")
    assert len(msgs) == 2
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id == last


def never_started(run_id: int, **kw) -> dict:
    return {**run_body(run_id, conclusion="startup_failure"), "event": "push", "pull_requests": [],
            "head_branch": "master", "head_sha": f"{run_id:040x}", "path": ".github/workflows/deploy.yml", **kw}


async def ci_events(db) -> list[tuple[str, int, int]]:
    return [(e.task_id, e.data["run_id"], e.data["run_attempt"])
            for e in await rows(db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed")]


async def test_workflow_that_never_starts_keeps_one_card(sqlite_db, github):
    """Every push fails to start: one card, one event per attempt, a new card only after the old one is closed."""
    github.no_jobs = True
    await start(sqlite_db, github)
    for run_id in (31, 32, 33):
        github.runs[run_id] = never_started(run_id)
        await add_mail(sqlite_db, run_id, f"g{run_id}")
        await add_mail(sqlite_db, run_id, f"g{run_id}-copy")
    result = await ci_service.run_once(github.transport())
    assert (result["card_opened"], result["notified"], result["duplicate"]) == (1, 2, 3)
    first = "ci-muai-master-31"
    assert await ci_events(sqlite_db) == [(first, 31, 1), (first, 32, 1), (first, 33, 1)]
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake") == []
    github.runs[33]["run_attempt"] = 2
    github.runs[34] = never_started(34, path=".github/workflows/docs.yml")
    for run_id in (33, 34):
        await add_mail(sqlite_db, run_id, f"again{run_id}")
    result = await ci_service.run_once(github.transport())
    assert (result["notified"], result["card_opened"]) == (1, 1)
    assert (await ci_events(sqlite_db))[-2:] == [(first, 33, 2), ("ci-muai-master-34", 34, 1)]
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", first))).status = "done"
    github.runs[35] = never_started(35)
    await add_mail(sqlite_db, 35, "g35")
    assert (await ci_service.run_once(github.transport()))["card_opened"] == 1


async def test_run_that_never_started_goes_to_the_card_of_its_pr(sqlite_db, github):
    github.no_jobs = True
    await start(sqlite_db, github)
    await card("fix-191", holder="claude")
    github.runs[36] = run_body(36, conclusion="startup_failure")
    await add_mail(sqlite_db, 36, "g36")
    assert (await ci_service.run_once(github.transport()))["notified"] == 1
    [message] = await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake")
    assert message.to_agent == "claude" and message.body.startswith("CI не запустился")


async def test_never_started_run_is_closed_by_a_later_green_one(sqlite_db, github):
    await start(sqlite_db, github)
    github.runs[37] = never_started(37)
    github.newest = {**github.runs[37], "id": 38, "run_number": 38, "conclusion": "success"}
    await add_mail(sqlite_db, 37, "g37")
    assert (await ci_service.run_once(github.transport()))["ignored"] == 1
    assert [i.reason for i in await rows(sqlite_db, OfficeMailItemRow)] == ["superseded_by_green"]


async def _unmatched(db, github):
    await start(db, github)
    github.runs[60] = _master(60)
    await add_mail(db, 60, "first")
    await add_mail(db, 60, "copy")
    assert await ci_service.run_once(github.transport()) == {"mode": "on", "card_opened": 1, "duplicate": 1}
    return "ci-muai-pr191-60"


async def test_new_incident_gets_one_prepared_pm_handoff(sqlite_db, github, monkeypatch):
    from dashboard import pm_supervision
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st
    from office_pm_helpers import listening, pm_turn, quota, subscription
    from test_inbox_dispatch import add
    from test_inbox_routing import here
    from test_pm_access_delivery import _grant
    from test_pm_complexity import SONNET, _profile
    from vera_shared.office import pm_executor_selection, pm_owner_choice
    from vera_shared.office.pm_ci_provenance import ci_provenance
    from vera_shared.office.pm_estimates import MISSING_ESTIMATE
    from vera_shared.room.claim_gate import check_new_lease

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    broker = subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "claude"), here("Live", "claude"),
              listening(_profile("Live", SONNET, "claude"), utc_naive_now()), quota("Live", "claude", runtime="claude-code"))
    key = await _unmatched(sqlite_db, github)
    doc = await st.require(office_pm.KIND, key)
    assert doc["estimate_pending"] and doc["trusted"] is False and doc["by_owner"] is False
    assert "mail-says-this" not in doc["goal"] and "/actions/runs/60/attempts/1" in doc["goal"]
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        assert (task.created_by, task.responsible, task.auto_pickup, task.waiting_reason) == (
            "intake", "PM", False, MISSING_ESTIMATE)
        # A missing estimate keeps the card out of the queue but no longer refuses an explicit claim.
        assert await check_new_lease(db, task, utc_naive_now(), agent="claude", via="claim") is None
    assert not await pm_supervision._signal("main", key, utc_naive_now() + timedelta(minutes=10))
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.status == "request") == []
    await pm_turn()
    ready = await st.require(office_pm.KIND, key)
    assert ready["state"] == "ready" and not ready["estimate_pending"]
    assert ready["work_estimate"]["hours"] == 2.5 and ready["qa_required"] is True
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        assert (task.created_by, task.responsible, task.auto_pickup, task.lease_holder) == (
            "intake", "Live", True, None)
        assert task.waiting_reason is None and task.fencing_token == 0
        policy = await pm_owner_choice.policy_for(db, task)
        assert pm_owner_choice.selected_target(task, policy) == ("claude", "Live")
        assert policy["executor_instance"] == "Live" and policy["executor_epoch"] == 1
        assert await pm_executor_selection.eligible(db, task, utc_naive_now(), ("Live",)) == ("Live",)
        assert await ci_provenance(db, task, policy)
        assert not await ci_provenance(db, task, dict(policy, ci_event_id=0))
    cards = await rows(sqlite_db, RoomTaskRow)
    assert len(cards) == 1
    requests = await rows(sqlite_db, RoomMessageRow, RoomMessageRow.status == "request")
    assert [(r.task_id, r.to_agent) for r in requests] == [(key, "claude")]
    journal = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.task_id == key)
    assert sum(e.kind == "created" for e in journal) == 1
    assert sum(e.kind == "ci_failed" for e in journal) == 1
    assert sum(e.kind == "qa_required" for e in journal) == 1
    assert sum("pm_work_estimate" in (e.data or {}) for e in journal) == 1
    broker.assert_awaited_once()


@pytest.mark.parametrize("latest", ["exact", "different_sha", "different_pr", "different_repo", "different_project"])
async def test_ci_current_qa_without_url_never_uses_stale_revision(sqlite_db, github, latest):
    from vera_shared.room.task_events import record_event

    await start(sqlite_db, github)
    await tasks.open_task(room="main", task_id="dev", agent="claude", title="fix", paths=None, project="Vera")
    data = {"repo": "muai", "pr": 191, "sha": SHA, "project": "Vera"}
    changes = {"exact": {}, "different_sha": {"sha": "ef" * 20}, "different_pr": {"pr": 192},
               "different_repo": {"repo": "AIbroker"}, "different_project": {"project": "SIM"}}
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="dev", kind="qa_submitted", agent="claude",
                           data=data, source_kind="agent")
        await record_event(db, room="main", task_id="dev", kind="qa_submitted", agent="claude",
                           data={**data, **changes[latest]}, source_kind="agent")
    github.runs[61] = run_body(61)
    await add_mail(sqlite_db, 61, "new")
    expected = "notified" if latest == "exact" else "ignored"
    assert (await ci_service.run_once(github.transport()))[expected] == 1
    pms = await rows(sqlite_db, ConsoleStudioItemRow, ConsoleStudioItemRow.kind == "office_pm")
    assert not pms
    failures = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed")
    assert [failure.task_id for failure in failures] == (["dev"] if latest == "exact" else [])


@pytest.mark.parametrize("marked_at", ["scan", "lock"])
async def test_personal_qa_card_does_not_consume_a_project_ci_failure(sqlite_db, github, monkeypatch, marked_at):
    from vera_shared.office.mail_intake import repository
    from vera_shared.room.task_events import record_event

    await start(sqlite_db, github)
    await tasks.open_task(room="main", task_id="dev", agent="claude", title="fix", paths=None, project="Vera")
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="dev", kind="qa_submitted", agent="claude",
                           data={"repo": "muai", "pr": 191, "sha": SHA, "project": "Vera"}, source_kind="agent")
        if marked_at == "scan":
            card = await db.get(RoomTaskRow, ("main", "dev"))
            card.personal = True

    if marked_at == "lock":
        lock_card = repository.lock_card

        async def lock_after_mark(db, task_id):
            await db.execute(
                update(RoomTaskRow).where(RoomTaskRow.room == "main", RoomTaskRow.task_id == "dev")
                .values(personal=True),
                execution_options={"synchronize_session": False},
            )
            return await lock_card(db, task_id)

        monkeypatch.setattr(repository, "lock_card", lock_after_mark)

    github.runs[61] = _master(61)
    await add_mail(sqlite_db, 61, "new")
    assert (await ci_service.run_once(github.transport()))["card_opened"] == 1
    [failure] = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed")
    assert failure.task_id == "ci-muai-pr191-61"
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "dev"))).personal is True


async def test_pm_intake_failure_rolls_back_card_and_cursor(sqlite_db, github, monkeypatch):
    from vera_shared.office.mail_intake import repository

    await start(sqlite_db, github)
    github.runs[62] = _master(62)
    event_id = await add_mail(sqlite_db, 62, "new")
    actual = repository.prepare_ci

    async def fail(*args):
        await actual(*args)
        raise RuntimeError("synthetic rollback")

    with monkeypatch.context() as patch:
        patch.setattr(repository, "prepare_ci", fail)
        with pytest.raises(RuntimeError, match="synthetic rollback"):
            await ci_service.run_once(github.transport())
    assert await rows(sqlite_db, RoomTaskRow) == []
    assert await rows(sqlite_db, OfficeMailItemRow) == []
    assert await rows(sqlite_db, ConsoleStudioItemRow, ConsoleStudioItemRow.kind == "office_pm") == []
    assert (await rows(sqlite_db, OfficeMailCursorRow))[0].last_event_id < event_id
    assert (await ci_service.run_once(github.transport()))["card_opened"] == 1


@pytest.mark.parametrize("field", ["waiting_decision_owner", "pending_handoff_to", "responsible"])
async def test_prepared_ci_respects_owner_and_other_holds(sqlite_db, github, monkeypatch, field):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st
    from office_pm_helpers import subscription

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    subscription(monkeypatch, registered=False)
    key = await _unmatched(sqlite_db, github)
    changes = {"waiting_decision_owner": "owner", "pending_handoff_to": "codex",
               "responsible": "Owner choice"}
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        setattr(task, field, changes[field])
    async with st.atomic(), st._use() as db:
        live = await st.require(office_pm.KIND, key)
        await office_pm.issue(db, dict(live, brief="Fix the failing CI job", work_estimate={"hours": 1, "reason": "test"},
                                       complexity="standard", models=["sonnet"], decision_reason="test", qa_required=True))
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        assert not task.auto_pickup and getattr(task, field) == changes[field]
    assert (await st.require(office_pm.KIND, key))["estimate_pending"]
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.status == "request") == []



async def test_source_appearing_during_pm_preparation_prevents_second_assignment(sqlite_db, github, monkeypatch):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st
    from office_pm_helpers import subscription
    from vera_shared.room.task_events import record_event

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    broker = subscription(monkeypatch, registered=False)
    key = await _unmatched(sqlite_db, github)
    await tasks.open_task(room="main", task_id="real-development", agent="claude", title="fix", paths=None,
                          project="Vera")
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="real-development", kind="qa_submitted", agent="claude",
                           data={"repo": "muai", "pr": 191, "sha": SHA, "project": "Vera"}, source_kind="agent")
    async with st.atomic(), st._use() as db:
        live = await st.require(office_pm.KIND, key)
        await office_pm.issue(db, dict(live, brief="Fix the failing CI job", work_estimate={"hours": 1, "reason": "test"},
                                       complexity="standard", models=["sonnet"], decision_reason="test", qa_required=True))
    doc = await st.require(office_pm.KIND, key)
    assert (doc["state"], doc["ci_source_task_id"], doc["estimate_pending"]) == ("ready", "real-development", True)
    from vera_shared.room.task_card import read_card
    view = (await read_card(room="main", task_id=key, events=10))["task"]["attention"]
    assert view["board_stage"] == "waiting" and not view["estimate_pending"]
    assert "real-development" in view["board_action"]["condition"]
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, ("main", key))
        assert not task.auto_pickup and task.waiting_decision_owner == "PM"
        assert "real-development" in task.waiting_reason and "GitHub" in task.waiting_reason
        # Disappearance is not GitHub proof. Even a late prepared brief must not issue the incident.
        source = await db.get(RoomTaskRow, ("main", "real-development"))
        source.status = "cancelled"
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, doc)
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.status == "request") == []
    broker.assert_not_awaited()
