"""Инциденты CI: одна карточка на PR и автозакрытие по фактам GitHub, не в обход ОТК."""
from __future__ import annotations

import re
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db import models_office_mail  # noqa: F401 — таблицы для create_all
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.mail_intake import ci_close, ci_github, ci_resolve, ci_service
from vera_shared.room import tasks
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
        self.newest: list[dict] = []
        self.compare = "ahead"
        self.receipt_revision = "ahead"
        self.deploy: str | None = "success"
        self.at_head = "1" * 40  # содержимое файла PR в выложенной версии; в слиянии "1…1"
        self.step = "success"
        self.path = ".github/workflows/deploy.yml"
        self.branch_pr: list[dict] | None = None
        self.sim_log: str | None = None
        self.sim_attempt = 1

    def merge(self, *, green_run: int = 100) -> None:
        self.pull.update(state="closed", merged_at="2026-12-27T10:00:00Z")
        self.green = [{**run_body(green_run, "success"), "event": "push",
                       "head_branch": "master", "head_sha": "ef" * 20, "path": self.path,
                       "run_started_at": "2026-12-28T16:03:35Z", "updated_at": "2026-12-28T16:07:39Z"}]

    def close(self) -> None:
        self.pull.update(state="closed", merged_at=None)

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/repos/zapleoceo/sim/actions/jobs/931/logs":
                return httpx.Response(200, text=self.sim_log) if self.sim_log else httpx.Response(403)
            if "/compare/" in path:
                status = self.compare if f"/compare/{MERGE}..." in path else self.receipt_revision
                return httpx.Response(200, json={"status": status})
            if path.endswith("/files"):
                if not path.startswith(f"/repos/{REPO}/"):
                    return httpx.Response(200, json=[{"filename": "backend/service.py"}])
                return httpx.Response(200, json=[{"filename": "vera3/shared/a.py"},
                                                 {"filename": "vera3/docs/a.md"}])
            if "/git/trees/" in path:
                blob = "1" * 40 if path.endswith(MERGE) else self.at_head
                if not path.startswith(f"/repos/{REPO}/"):
                    return httpx.Response(200, json={"truncated": False, "tree": [
                        {"type": "blob", "mode": "100644", "path": "backend/service.py", "sha": blob}]})
                return httpx.Response(200, json={"truncated": False, "tree": [
                    {"type": "blob", "mode": "100644", "path": "vera3/shared/a.py", "sha": blob},
                    {"type": "blob", "mode": "100644", "path": "vera3/docs/a.md", "sha": path[-40:]}]})
            if path.endswith("/commits") and "/pulls/" in path:
                return httpx.Response(200, json=[{"sha": SHA}])
            if "/pulls/" in path:
                return httpx.Response(200, json={"changed_files": 2 if path.startswith(f"/repos/{REPO}/") else 1, **self.pull})
            if path.endswith(f"/commits/{SHA}/pulls") or "/commits/" in path:
                commit = [] if self.branch_pr is not None else [{"number": 191}]
                return httpx.Response(200, json=commit)
            if path.endswith("/pulls"):
                return httpx.Response(200, json=self.branch_pr or [])
            if path.endswith("/runs/15/attempts/1"):
                return httpx.Response(200, json={**run_body(15), "run_started_at": "2026-12-28T15:58:41Z"})
            if path.endswith("/runs"):
                green = request.url.params.get("status") == "success"
                runs = self.green if green else self.newest
                return httpx.Response(200, json={"workflow_runs": runs, "total_count": len(runs)})
            if path.endswith("/jobs"):
                if path == "/repos/zapleoceo/sim/actions/runs/100/attempts/1/jobs":
                    return httpx.Response(200, json={"total_count": 1, "jobs": [{
                        "name": "Deploy production", "id": 931, "head_sha": "ef" * 20,
                        "run_id": 100, "run_attempt": self.sim_attempt, "conclusion": self.deploy,
                        "steps": [{"name": "Readiness smoke", "conclusion": self.step,
                                   "started_at": "2026-12-28T16:07:14Z", "completed_at": "2026-12-28T16:07:30Z"}],
                    }]})
                steps = [{"name": "Trigger restricted deploy", "conclusion": self.step}]
                deploy = [{"name": "deploy", "conclusion": self.deploy,
                           "run_id": int(path.split("/")[-4]), "run_attempt": int(path.split("/")[-2]),
                           "head_sha": "ef" * 20,
                           "steps": steps}] if self.deploy else []
                return httpx.Response(200, json={"total_count": 1 + len(deploy), "jobs": [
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
    # These scenarios start from a release incident. A branch alone no longer opens one.
    github.runs[run_id] = {**run_body(run_id), "event": "push", "head_branch": "master", **changes}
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


@pytest.mark.parametrize("repo,case,expected", [
    ("aibroker", "ok", "closed"), ("aibroker", "skip", "unresolved"),
    ("aibroker", "revert", "unresolved"), ("unknown", "ok", "unresolved"),
    ("sim", "ok", "closed"), ("sim", "skip", "unresolved"), ("sim", "wrong", "unresolved"),
    ("sim", "truncated", "unresolved"), ("sim", "ambiguous", "unresolved"),
    ("sim", "outside", "unresolved"),
    ("sim", "no-log", "unresolved"), ("sim", "attempt", "unresolved"), ("sim", "revert", "unresolved"),
])
async def test_unclaimed_incident_requires_server_revision(sqlite_db, github, repo, case, expected):
    await incident(sqlite_db, github)
    async with sqlite_db() as db:
        failure = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "ci_failed"))
        failure.data = {**failure.data, "repo": f"zapleoceo/{repo}"}
    if repo == "sim":
        github.path = ".github/workflows/ci.yml"
        github.pull["base"] = {"ref": "main", "repo": {"default_branch": "main"}}
        github.sim_attempt = 2 if case == "attempt" else 1
        head = "ef" * 20
        output = "00" * 20 if case == "wrong" else head
        if case == "ambiguous":
            output = "11" * 20 + "\n2026-12-28T16:07:30.6890710Z " + head
        if case != "no-log":
            github.sim_log = (f"##[group]Run checkout\n##[endgroup]\n{head}\n2026-12-28T16:07:14Z ##[group]Run SSH\n"
                              "cat /var/www/sim/REVISION\n##[endgroup]\n"
                              f"2026-12-28T16:07:30.6890710Z {output}\n")
            if case == "outside":
                github.sim_log = github.sim_log.replace("16:07:30", "16:07:40")
            if case != "truncated":
                github.sim_log += f"2026-12-28T16:07:30.6941666Z ##[group]Run cleanup\n{head}\n"
    if case == "skip":
        github.step = "skipped"
    if case == "revert":
        github.at_head = "22" * 20
    github.merge()
    github.green[0]["head_branch"] = github.pull["base"]["ref"]
    github.newest = list(github.green)
    assert (await ci_close.run_once(github.transport()))[expected] == 1
    row = await card(sqlite_db)
    assert row.status == ("done" if expected == "closed" else "open")
    assert row.fencing_token == 0 and not row.lease_holder


@pytest.mark.parametrize("head,start", [(None, "2026-12-28T16:07:14Z"), ("broken", "2026-12-28T16:07:14Z"),
                                        (SHA, None), (SHA, "2026-12-28T16:07:14Z")])
async def test_sim_receipt_needs_valid_head_and_timestamps(github, head, start):
    github.sim_log = ("2026-12-28T16:07:14Z ##[group]Run SSH\ncat /var/www/sim/REVISION\n"
                      f"##[endgroup]\n{SHA}\n2026-12-28T16:07:30Z ##[group]Run cleanup\n")
    async with ci_github.client(github.transport()) as http:
        job = {"id": 931, "head_sha": head}
        step = {"started_at": start, "completed_at": "2026-12-28T16:07:30Z"}
        assert not await ci_resolve._sim_revision(http, job, step, head)
        assert not await ci_resolve._sim_revision(http, {}, {}, head)


@pytest.mark.parametrize("env,outcome", [
    (None, "unresolved"), ("{bad", "unresolved"), (f'{{"{REPO}": ["x"]}}', "unresolved"),
    (f'{{"{REPO}": [".github/workflows/deploy.yml", "deploy", "Trigger restricted deploy"]}}', "closed"),
])
async def test_receipt_of_another_repo_comes_from_the_environment(sqlite_db, github, monkeypatch, env, outcome):
    monkeypatch.setattr(ci_resolve, "DEPLOY_RECEIPTS", {})
    if env:
        monkeypatch.setenv(ci_resolve.RECEIPTS_ENV, env)
    await incident(sqlite_db, github)
    github.merge()
    assert (await ci_close.run_once(github.transport()))[outcome] == 1
    assert (await card(sqlite_db)).status == ("done" if outcome == "closed" else "open")


@pytest.mark.parametrize(("repo", "receipt_revision", "rolled_back", "newer", "resolved"), [
    ("zapleoceo/aibroker", "ahead", False, None, True),
    ("zapleoceo/aibroker", "behind", False, None, False),
    ("zapleoceo/aibroker", "ahead", True, None, False),
    ("zapleoceo/sim", "ahead", False, None, False),
    ("zapleoceo/aibroker", "ahead", False, "failure", False),
    ("zapleoceo/aibroker", "ahead", False, "cancelled", False),
    ("zapleoceo/aibroker", "ahead", False, "pending", False),
    ("zapleoceo/muai", "ahead", False, "failure", True),
])
async def test_deploy_receipt_requires_a_supported_current_workflow(github, repo, receipt_revision, rolled_back,
                                                                   newer, resolved):
    github.merge()
    github.receipt_revision = receipt_revision
    github.newest = list(github.green)
    if newer:
        pending = newer == "pending"
        github.newest.insert(0, {**github.green[0], "id": 101, "event": "workflow_dispatch",
                                 "run_started_at": "2026-12-28T16:10:00Z",
                                 "status": "in_progress" if pending else "completed",
                                 "conclusion": None if pending else newer})
    if rolled_back:
        github.at_head = "2" * 40
    async with ci_github.client(github.transport()) as http:
        result = await ci_resolve.resolve(http, repo, (191,), ((15, 1),), (1,))
    if resolved:
        assert result and result.deploys == (100,)
    else:
        assert result is None


@pytest.mark.parametrize("result", ["cancelled", "failure", None])
async def test_older_id_retried_after_green_must_not_close(github, result):
    github.merge()
    github.newest = [*github.green, {**github.green[0], "id": 12, "run_attempt": 2,
                                     "run_started_at": "2026-12-28T16:15:00Z",
                                     "status": "completed" if result else "in_progress", "conclusion": result}]
    async with ci_github.client(github.transport()) as http:
        assert await ci_resolve.resolve(http, "zapleoceo/aibroker", (370,), ((15, 1),), (7,)) is None


@pytest.mark.parametrize("spoil", [
    lambda g: None,
    lambda g: (g.merge(), g.green.clear()),
    lambda g: g.merge(green_run=14),
    lambda g: (g.merge(), setattr(g, "compare", "behind")),
    lambda g: (g.merge(), setattr(g, "deploy", "skipped")),
    lambda g: (g.merge(), setattr(g, "deploy", None)),
    lambda g: (g.merge(), g.pull["base"].update(ref="feature")),
    lambda g: (g.merge(), setattr(g, "at_head", "2" * 40)),
    lambda g: (g.merge(), setattr(g, "step", "skipped")),
    lambda g: (setattr(g, "path", ".github/workflows/listener-tests.yml"), g.merge()),
], ids=["open", "no-green", "green-before-failure", "green-without-merge", "deploy-skipped",
        "no-deploy-job", "merged-into-branch", "change-undone-by-hand", "no-server-receipt",
        "not-the-deploy-workflow"])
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
async def test_open_review_does_not_hold_a_shipped_incident(sqlite_db, github, kind):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind=kind, agent="codex",
                           data={"sha": "a" * 40, "project": "Vera"})
    github.merge()
    assert (await ci_close.run_once(github.transport()))["closed"] == 1
    assert (await card(sqlite_db)).status == "done"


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


@pytest.mark.parametrize("data", [{"run_id": "x"}, {"prs": 7}, {"workflow": {}}, {"prs": [{}]}])
async def test_broken_event_does_not_stop_the_pass(sqlite_db, github, data):
    await incident(sqlite_db, github)
    async with get_session() as s:
        await record_event(s, room="main", task_id=CARD, kind="ci_failed", agent="intake",
                           data={"repo": REPO, "run_id": 15, "run_attempt": 1, **data})
        s.add(RoomTaskRow(room="main", task_id="ci-other", title="x", created_by="intake",
                          status="open", fencing_token=0, paths=[], project="Vera", refs=[],
                          created_at=utc_naive_now(), updated_at=utc_naive_now()))
        await record_event(s, room="main", task_id="ci-other", kind="ci_failed", agent="intake",
                           data={"repo": REPO, "run_id": 15, "run_attempt": 1, "prs": [191],
                                 "workflow": 7})
    github.merge()
    assert await ci_close.run_once(github.transport()) == {"mode": "on", "closed": 1}
    assert (await card(sqlite_db)).status == "open"


async def test_legacy_family_card_without_mark_is_personal(sqlite_db, github):
    await incident(sqlite_db, github)
    await change(personal=None, project="Family")
    github.merge()
    assert await ci_close.run_once(github.transport()) == {"mode": "on"}


async def test_ref_alone_proves_nothing(sqlite_db, github):
    github.branch_pr = []
    await add_mail(sqlite_db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    assert (await fail(sqlite_db, github, 15, pull_requests=[]))["card_opened"] == 1
    async with get_session() as s:
        row = (await s.execute(select(RoomTaskRow))).scalar_one()
        row.refs = [{"kind": "url", "ref": PR_URL}]  # PR в событии нет: ссылку добавили руками
    github.close()
    assert await ci_close.run_once(github.transport()) == {"mode": "on"}


async def test_development_card_is_closed_by_its_holder_without_review(sqlite_db, github):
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
    closed = await tasks.release(room="main", task_id="dev-1", agent="acer", status="done",
                                 fencing_token=claimed["fencing_token"])
    assert closed["status"] == "done"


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


@pytest.mark.parametrize("claimed", [False, True])
async def test_external_resolution_can_close_estimated_but_unclaimed_incident(sqlite_db, github, monkeypatch, claimed):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st

    # Self-pickup is still respected. No addressed offer goes to the Dispatcher.
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "vera")
    await incident(sqlite_db, github)
    async with st.atomic(), st._use() as db:
        live = await st.require(office_pm.KIND, CARD)
        await office_pm.issue(db, dict(live, brief="Fix the failed CI job",
                                       work_estimate={"hours": 1, "reason": "Inspect one failed check"},
                                       complexity="standard", models=["sonnet"], decision_reason="test", qa_required=True))
    row = await card(sqlite_db)
    assert row.auto_pickup and row.responsible == "PM" and row.fencing_token == 0
    assert await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "qa_required")
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.status == "request") == []
    if claimed:
        await change(status="in_progress", lease_holder="codex", fencing_token=1,
                     lease_until=utc_naive_now() + timedelta(minutes=10))
    github.merge()
    assert (await ci_close.run_once(github.transport()))["closed"] == 1
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, await st.require(office_pm.KIND, CARD))
    assert (await card(sqlite_db)).status == "done"



async def test_follow_up_needing_incident_cannot_own_its_fix(sqlite_db, github):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st

    await incident(sqlite_db, github)
    await tasks.open_task(room="main", task_id="source", agent="codex", title="install", paths=None,
                          project="Vera", refs=[{"kind": "url", "ref": PR_URL}], depends_on=[CARD])
    async with st.atomic(), st._use() as db:
        doc = await st.require(office_pm.KIND, CARD)
        assert not await office_pm._hold_linked_ci(db, await db.get(RoomTaskRow, ("main", CARD)), doc)
    assert not (await st.require(office_pm.KIND, CARD)).get("ci_source_task_id")


async def test_linked_source_wait_closes_only_on_github_proof(sqlite_db, github):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st

    await incident(sqlite_db, github)
    await tasks.open_task(room="main", task_id="source", agent="codex", title="fix", paths=None, project="Vera",
                          refs=[{"kind": "url", "ref": PR_URL}])
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, await st.require(office_pm.KIND, CARD))
    row = await card(sqlite_db)
    assert row.waiting_decision_owner == "PM" and not row.auto_pickup
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    assert (await card(sqlite_db)).status == "open"
    github.merge()
    assert (await ci_close.run_once(github.transport()))["closed"] == 1
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "source"))).status == "open"
    assert (await card(sqlite_db)).status == "done"


@pytest.mark.parametrize("scenario, outcome", [
    ("still_failed", "pm_requeued"), ("changed_head", "unresolved"), ("new_run", "unresolved"),
    ("cancelled", "pm_review"), ("missing", "pm_review"), ("active", "unresolved"), ("owner_pause", "unresolved"),
    ("deployed", "closed"), ("another_source", "unresolved"),
    ("downstream", "pm_requeued"), ("merged_push", "pm_requeued"), ("wrong_merge", "unresolved"),
    ("source_paused", "unresolved"), ("source_leased", "unresolved"),
])
async def test_pm_source_hold_reconciles_only_exact_current_failure(sqlite_db, github, monkeypatch, scenario, outcome):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st
    from office_pm_helpers import pm_turn, subscription
    from vera_shared.office.pm_estimates import MISSING_ESTIMATE
    from vera_shared.room.owner_actions import pause_by_owner

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    broker = subscription(monkeypatch, registered=False)
    await incident(sqlite_db, github)
    github.runs[15].update(repository={"full_name": REPO}, head_repository={"full_name": REPO}, run_number=15)
    github.newest = [github.runs[15]]
    await tasks.open_task(room="main", task_id="source", agent="claude", title="fix", paths=None,
                          project="Vera", refs=[{"kind": "url", "ref": PR_URL}])
    async with st.atomic(), st._use() as db:
        doc = await st.require(office_pm.KIND, CARD)
        await office_pm.issue(db, dict(doc, brief="Fix", work_estimate={"hours": 1, "reason": "test"},
                                       complexity="standard", models=["sonnet"], decision_reason="test", qa_required=True))
    held = await st.require(office_pm.KIND, CARD)
    assert held["ci_source_task_id"] == "source" and held["estimate_pending"]
    async with sqlite_db() as db:
        source = await db.get(RoomTaskRow, ("main", "source"))
        if scenario in ("downstream", "merged_push", "wrong_merge", "source_paused", "source_leased"):
            source.depends_on = [CARD]
            if scenario == "source_leased":
                source.lease_holder = "codex"
        elif scenario == "missing":
            await db.delete(source)
        else:
            source.status = "cancelled" if scenario == "cancelled" else "open" if scenario == "active" else "done"
    if scenario in ("merged_push", "wrong_merge"):
        github.runs[15].update(event="push", head_branch="master")
        github.pull.update(state="closed", merged_at="2026-12-27T10:00:00Z",
                           merge_commit_sha=SHA if scenario == "merged_push" else MERGE)
    elif scenario == "source_paused":
        await pause_by_owner(room="main", task_id="source", reason="Wait")
    elif scenario == "changed_head":
        github.pull["head"]["sha"] = "c" * 40
    elif scenario == "new_run":
        github.newest = [{**github.runs[15], "id": 16, "status": "in_progress"}]
    elif scenario == "owner_pause":
        await pause_by_owner(room="main", task_id=CARD, reason="Wait")
    elif scenario == "deployed":
        github.merge()
    elif scenario == "another_source":
        await tasks.open_task(room="main", task_id="other", agent="claude", title="fix", paths=None,
                              project="Vera", refs=[{"kind": "url", "ref": PR_URL}])
    assert (await ci_close.run_once(github.transport()))[outcome] == 1
    result = await st.require(office_pm.KIND, CARD)
    row = await card(sqlite_db)
    assert not row.auto_pickup and not row.lease_holder
    assert await rows(sqlite_db, RoomMessageRow, RoomMessageRow.status == "request") == []
    if outcome == "pm_requeued":
        assert (result["state"], result["estimate_pending"], result["ci_source_task_id"]) == ("queued", True, None)
        assert result["attempts"] == held["attempts"] + 1 and result["work_estimate"] is None
        assert row.waiting_reason == MISSING_ESTIMATE and row.waiting_decision_owner is None
        assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
        await pm_turn()
        assert broker.await_count == 1
        assert (await st.require(office_pm.KIND, CARD))["work_estimate"]["hours"] == 2.5
    elif outcome == "pm_review":
        assert result["ci_review"] and result["estimate_pending"] and row.waiting_until is None
        assert row.waiting_decision_owner == "PM" and "отменён" in row.waiting_reason
        assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
        broker.assert_not_awaited()
    elif outcome == "closed":
        assert row.status == "done"
        assert (await ci_close.run_once(github.transport())) == {"mode": "on"}
        broker.assert_not_awaited()
    else:
        assert result["ci_source_task_id"] == "source" and not result.get("ci_review")
        broker.assert_not_awaited()


@pytest.mark.parametrize("case", [
    "ok", "paused", "skipped", "newer", "changed", "fork", "wrong_merge", "wrong_branch",
    "rerouted", "rerouted_pause", "rerouted_goal", "rerouted_lease", "rerouted_owner", "rerouted_unproven",
])
async def test_merged_listener_ci_closes_incident_only(sqlite_db, github, monkeypatch, case):
    from dashboard.console import office_pm
    from dashboard.console.studio_team import state as st
    from vera_shared.office.mail_intake import ci_listener
    from vera_shared.room.owner_actions import pause_by_owner

    await add_mail(sqlite_db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    assert (await fail(sqlite_db, github, 15, workflow_id=ci_listener.WORKFLOW))["card_opened"] == 1
    await tasks.open_task(room="main", task_id="install", agent="codex", title="install", paths=None,
                          project="Vera", refs=[{"kind": "url", "ref": PR_URL}])
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, await st.require(office_pm.KIND, CARD))
    async with sqlite_db() as db:
        source = await db.get(RoomTaskRow, ("main", "install"))
        source.depends_on = [CARD]
    if case.startswith("rerouted"):
        from vera_shared.room.owner_task_actions import continue_by_owner
        from vera_shared.room.source_kind import AGENT, HUMAN, writing_as
        from vera_shared.room.task_metadata import correct_metadata

        await continue_by_owner(room="main", task_id=CARD, reason="Resume")
        current = await card(sqlite_db)
        assert current.auto_pickup
        with writing_as(HUMAN if case == "rerouted_owner" else AGENT):
            await correct_metadata(room="main", task_id=CARD, agent="dot", reason="Review",
                                   expected_updated_at=current.updated_at.isoformat(),
                                   responsible="review-session", next_action="Check CI")
        if case == "rerouted_goal":
            doc = await st.require(office_pm.KIND, CARD)
            await st.put(office_pm.KIND, CARD, dict(doc, goal="Additional development"))
        if case == "rerouted_lease":
            await change(lease_holder="another", fencing_token=1)
        if case == "rerouted_unproven":
            await change(next_action="Other work")
    if case in ("paused", "rerouted_pause"):
        await pause_by_owner(room="main", task_id=CARD, reason="Wait")
    github.pull.update(number=191, merged=True, merged_at="2026-12-27T10:00:00Z", state="closed",
                       merge_commit_sha=MERGE if case == "wrong_merge" else SHA)
    github.pull["base"]["repo"]["full_name"] = REPO
    old = github.runs[15]
    old.update(repository={"full_name": REPO}, head_repository={"full_name": REPO}, run_number=15,
               path=ci_listener.PATH, run_started_at="2026-12-28T15:58:41Z")
    new = dict(old, id=16, run_number=16, head_sha="ef" * 20, conclusion="success",
               run_started_at="2026-12-28T16:01:41Z")
    if case == "fork":
        new["head_repository"] = {"full_name": "elsewhere/muai"}
    if case == "wrong_branch":
        new["head_branch"] = "dev"
    github.newest = [new]
    if case == "newer":
        github.newest.insert(0, dict(new, id=17, status="in_progress", run_started_at="2026-12-28T16:03:41Z"))
    original = ci_github.get

    async def get(http, path, params=None):
        if "/compare/" in path:
            changed = case == "changed" and path.endswith("...master")
            return {"status": "ahead", "files": [{"filename": "vera-listener/src/file.py"}] if changed else []}
        if path.endswith("/jobs"):
            run = old if "/15/" in path else new
            jobs = []
            for name in ("test", "windows-tray"):
                steps = [{"name": step, "conclusion": "skipped" if case == "skipped" and step == "Ruff" else "success"}
                         for step in ("Install test deps", "Pytest", "Ruff")]
                jobs.append({"name": name, "run_id": run["id"], "run_attempt": 1, "head_sha": run["head_sha"], "steps": steps,
                                 "conclusion": "failure" if run is old and name == "test" else "success"})
            return {"total_count": len(jobs), "jobs": jobs}
        return await original(http, path, params)

    monkeypatch.setattr(ci_github, "get", get)
    result = await ci_close.run_once(github.transport())
    row = await card(sqlite_db)
    if case in ("ok", "rerouted"):
        assert result["closed"] == 1 and row.status == "done" and "Установка на устройстве" in row.note
    else:
        assert row.status == "open"
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "install"))).status == "open"
