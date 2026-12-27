"""Инциденты CI: одна карточка на PR и автозакрытие по фактам GitHub, не в обход ОТК."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db import models_office_mail  # noqa: F401 — таблицы для create_all
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.mail_intake import ci_close, ci_github, ci_resolve, ci_service
from vera_shared.room import tasks
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_mail_fake import (  # noqa: E402
    MAILBOX,
    PR_URL,
    REPO,
    SHA,
    add_mail,
    run_body,
)

pytestmark = pytest.mark.asyncio

CARD = "ci-muai-pr191-15"
MERGE = "cd" * 20


class Github:
    """PR 191 и прогоны master: что слито, что выложено, что в зелёном прогоне."""

    def __init__(self) -> None:
        self.pull = {"state": "open", "merged_at": None, "merge_commit_sha": MERGE,
                     "base": {"ref": "master", "repo": {"default_branch": "master"}},
                     "head": {"sha": SHA}}
        self.runs: dict[int, dict] = {}
        self.green: list[dict] = []
        self.compare = "ahead"
        self.deploy: str | None = "success"
        self.later: list[str] = []  # сообщения коммитов после слияния
        self.branch_pr: list[dict] | None = None

    def merge(self, *, green_run: int = 100) -> None:
        self.pull.update(state="closed", merged_at="2026-12-27T10:00:00Z")
        self.green = [{**run_body(green_run, "success"), "event": "push",
                       "head_branch": "master", "head_sha": "ef" * 20}]

    def close(self) -> None:
        self.pull.update(state="closed", merged_at=None)

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "/compare/" in path:
                return httpx.Response(200, json={"status": self.compare, "commits": [
                    {"commit": {"message": m}} for m in self.later]})
            if path.endswith("/commits") and "/pulls/" in path:
                return httpx.Response(200, json=[{"sha": SHA}])
            if "/pulls/" in path:
                return httpx.Response(200, json=self.pull)
            if path.endswith(f"/commits/{SHA}/pulls") or "/commits/" in path:
                commit = [] if self.branch_pr is not None else [{"number": 191}]
                return httpx.Response(200, json=commit)
            if path.endswith("/pulls"):
                return httpx.Response(200, json=self.branch_pr or [])
            if path.endswith("/runs"):
                green = request.url.params.get("status") == "success"
                return httpx.Response(200, json={"workflow_runs": self.green if green else []})
            if path.endswith("/jobs"):
                deploy = [{"name": "deploy", "conclusion": self.deploy}] if self.deploy else []
                return httpx.Response(200, json={"jobs": [
                    {"name": "test", "conclusion": "failure"}, *deploy]})
            return httpx.Response(200, json=self.runs[int(re.search(r"/runs/(\d+)", path)[1])])
        return httpx.MockTransport(handle)


@pytest.fixture
def github(monkeypatch) -> Github:
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    ci_service._attempts.clear()
    return Github()


async def fail(db, github: Github, run_id: int, **changes) -> dict:
    github.runs[run_id] = {**run_body(run_id), **changes}
    await add_mail(db, run_id, f"g{run_id}")
    return await ci_service.run_once(github.transport())


async def incident(db, github: Github) -> None:
    await add_mail(db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    assert (await fail(db, github, 15))["card_opened"] == 1


async def change(**fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", CARD))
        for name, value in fields.items():
            setattr(row, name, value)


async def card(db) -> RoomTaskRow:
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", CARD))


async def rows(db, model, *where):
    async with db() as s:
        return list((await s.execute(select(model).where(*where))).scalars())


async def test_merged_and_deployed_closes_with_proof_and_tells_the_holder(sqlite_db, github):
    await incident(sqlite_db, github)
    await change(status="in_progress", lease_holder="codex", fencing_token=2,
                 lease_until=utc_naive_now().replace(year=2099))
    github.merge()
    assert (await ci_close.run_once(github.transport()))["closed"] == 1
    row = await card(sqlite_db)
    assert (row.status, row.lease_holder, row.lease_until) == ("done", None, None)
    assert PR_URL in row.note and f"/{REPO}/actions/runs/100" in row.note
    [done] = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "done")
    assert (done.agent, done.fencing_token) == ("intake", 2)
    assert done.data["incident"] == {"repo": REPO, "merged": [191], "closed": [],
                                     "deploys": [100]}
    [msg] = await rows(sqlite_db, RoomMessageRow, RoomMessageRow.from_agent == "intake")
    assert (msg.to_agent, msg.status) == ("codex", "info")


async def test_closed_without_merge_closes(sqlite_db, github):
    await incident(sqlite_db, github)
    github.close()
    assert (await ci_close.run_once(github.transport()))["closed"] == 1
    assert "без слияния" in (await card(sqlite_db)).note


@pytest.mark.parametrize("spoil", [
    lambda g: None,
    lambda g: (g.merge(), g.green.clear()),
    lambda g: g.merge(green_run=14),
    lambda g: (g.merge(), setattr(g, "compare", "behind")),
    lambda g: (g.merge(), setattr(g, "deploy", "skipped")),
    lambda g: (g.merge(), setattr(g, "deploy", None)),
    lambda g: (g.merge(), g.pull["base"].update(ref="feature")),
], ids=["open", "no-green", "green-before-failure", "green-without-merge", "deploy-skipped",
        "no-deploy-job", "merged-into-branch"])
async def test_unproven_stays_open(sqlite_db, github, spoil):
    await incident(sqlite_db, github)
    spoil(github)
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    assert (await card(sqlite_db)).status == "open"


@pytest.mark.parametrize("fields", [{"recovery_hold": True}, {"waiting_decision_owner": "owner",
                                                             "waiting_reason": "ждём"},
                                    {"pending_handoff_to": "dot"}])
async def test_paused_card_stays(sqlite_db, github, fields):
    await incident(sqlite_db, github)
    await change(**fields)
    github.merge()
    assert (await ci_close.run_once(github.transport()))["paused"] == 1
    assert (await card(sqlite_db)).status == "open"


@pytest.mark.parametrize("kind", ["qa_submitted", "qa_fallback", "qa_rejected"])
async def test_code_handed_in_for_review_is_not_closed_around_it(sqlite_db, github, kind):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind=kind, agent="codex",
                           data={"sha": "a" * 40, "project": "Vera"})
    github.merge()
    assert (await ci_close.run_once(github.transport()))["qa"] == 1
    assert (await card(sqlite_db)).status == "open"


async def test_snoozed_by_owner_stays(sqlite_db, github):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind="watchdog_action", agent="owner",
                           data={"action": "owner_snooze", "until": "2099-01-01T00:00:00"})
    github.merge()
    assert (await ci_close.run_once(github.transport()))["paused"] == 1


async def test_review_of_another_pr_is_not_covered_by_the_first(sqlite_db, github):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind="qa_passed", agent="office-qa",
                           data={"repo": "muai", "pr": 200, "project": "Vera"})
    github.close()
    assert (await ci_close.run_once(github.transport()))["qa"] == 1
    assert (await card(sqlite_db)).status == "open"


@pytest.mark.parametrize("message", [f'Revert "x"\n\nThis reverts commit {MERGE}.',
                                     f"This reverts commit {SHA}.", f"Reverts {REPO}#191",
                                     "Merge pull request #200 from zapleoceo/revert-191-fix"])
async def test_reverted_merge_is_not_shipped(sqlite_db, github, message):
    await incident(sqlite_db, github)
    github.merge()
    github.later = ["feat: other", message]
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1


async def test_successful_rerun_of_the_failed_run_counts(sqlite_db, github):
    await incident(sqlite_db, github)
    github.merge(green_run=15)
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    github.green[0]["run_attempt"] = 2
    assert (await ci_close.run_once(github.transport()))["closed"] == 1


@pytest.mark.parametrize("head,found", [(SHA, (191,)), ("99" * 20, (191,))])
async def test_branch_lookup_needs_the_failed_commit(sqlite_db, github, head, found):
    github.branch_pr = [{"number": 191, "head": {"sha": head}}]
    await incident(sqlite_db, github)
    assert PR_URL in [r["ref"] for r in (await card(sqlite_db)).refs]


async def test_older_pr_of_a_reused_branch_is_not_picked(sqlite_db, github):
    github.branch_pr = [{"number": 7, "head": {"sha": "99" * 20}}]
    github.runs[15] = {**run_body(15), "pull_requests": [], "head_sha": "77" * 20}
    async with ci_github.client(github.transport()) as http:
        run = await ci_github.fetch_run(http, REPO, 15)
        assert await ci_github.prs_of_run(http, run) == ()


async def test_verdict_on_an_older_version_does_not_cover_the_merged_one(sqlite_db, github):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind="qa_passed", agent="office-qa",
                           data={"repo": "muai", "pr": 191, "sha": "a" * 40, "project": "Vera"})
    github.merge()
    assert (await ci_close.run_once(github.transport()))["qa"] == 1


async def test_card_made_personal_while_github_answered_is_left_alone(sqlite_db, github,
                                                                      monkeypatch):
    await incident(sqlite_db, github)
    github.merge()
    resolve = ci_resolve.resolve

    async def turned_personal(*args):
        await change(personal=True)
        return await resolve(*args)

    monkeypatch.setattr(ci_resolve, "resolve", turned_personal)
    assert (await ci_close.run_once(github.transport()))["gone"] == 1
    assert (await card(sqlite_db)).status == "open"


async def test_broken_event_does_not_stop_the_pass(sqlite_db, github):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind="ci_failed", agent="intake",
                           data={"run_id": "x"})
    github.merge()
    assert await ci_close.run_once(github.transport()) == {"mode": "on"}


async def test_development_card_keeps_its_review_rule(sqlite_db, github):
    await incident(sqlite_db, github)
    await tasks.open_task(room="main", task_id="dev-1", agent="acer", title="fix", paths=None,
                          refs=[{"kind": "url", "ref": PR_URL}])
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "dev-1"))
        row.project = "Vera"
    claimed = await tasks.claim(room="main", task_id="dev-1", agent="acer", lease_seconds=600)
    github.merge()
    await ci_close.run_once(github.transport())
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "dev-1"))).status == "in_progress"
    with pytest.raises(TaskBusy):
        await tasks.release(room="main", task_id="dev-1", agent="acer", status="done",
                            fencing_token=claimed["fencing_token"])


async def test_run_without_pr_number_joins_the_same_card(sqlite_db, github):
    await incident(sqlite_db, github)
    result = await fail(sqlite_db, github, 16, pull_requests=[], event="workflow_dispatch",
                        head_branch="master")
    assert result["notified"] == 1
    assert [r.task_id for r in await rows(sqlite_db, RoomTaskRow)] == [CARD]


async def test_late_mail_about_a_shipped_pr_opens_nothing(sqlite_db, github):
    await incident(sqlite_db, github)
    github.merge()
    await ci_close.run_once(github.transport())
    assert (await fail(sqlite_db, github, 16))["ignored"] == 1
    assert [r.status for r in await rows(sqlite_db, RoomTaskRow)] == ["done"]


@pytest.mark.parametrize("mode,outcome", [("dry", "would_close"), ("off", None)])
async def test_dry_and_off_change_nothing(sqlite_db, github, monkeypatch, mode, outcome):
    await incident(sqlite_db, github)
    github.merge()
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", mode)
    result = await ci_close.run_once(github.transport())
    assert outcome is None or result[outcome] == 1
    assert (await card(sqlite_db)).status == "open"
