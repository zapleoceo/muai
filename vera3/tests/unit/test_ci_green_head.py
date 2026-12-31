"""Only the verified current head can retire an untouched standalone incident."""
from __future__ import annotations

import httpx
import pytest
from test_office_ci_incident_close import (
    CARD,
    PR_URL,
    REPO,
    SHA,
    Github,
    card,
    change,
    github,
    incident,
    rows,
    run_body,
)
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.mail_intake import (
    ci_close,
    ci_github,
    ci_green_head,
    ci_resolve,
)
from vera_shared.room.owner_actions import pause_by_owner

__all__ = ["github"]
pytestmark = pytest.mark.asyncio
HEAD = "d3" * 20


class Branch:
    def __init__(self, api: Github) -> None:
        self.api = api
        repo = {"full_name": REPO, "default_branch": "master"}
        api.pull.update(number=191, merged=False, base={"ref": "master", "repo": repo},
                        head={"ref": "fix/things", "repo": repo, "sha": HEAD})
        identity = {"repository": repo, "head_repository": repo, "path": ".github/workflows/ci.yml"}
        self.old = dict(run_body(15), run_number=8, **identity)
        self.new = dict(run_body(17, "success"), run_number=9, head_sha=HEAD, **identity)
        api.runs.update({15: self.old, 17: self.new})
        api.newest = [self.new]
        self.job = {"name": "test", "id": 91, "run_id": 15, "run_attempt": 1, "head_sha": SHA,
                    "status": "completed", "conclusion": "failure"}
        self.jobs = {"total_count": 1, "jobs": [self.job]}
        self.green_job = dict(self.job, id=92, run_id=17, head_sha=HEAD, conclusion="success")
        self.green_jobs = {"total_count": 1, "jobs": [self.green_job]}
        self.moved = False

    def transport(self) -> httpx.MockTransport:
        base = self.api.transport()

        async def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/jobs"):
                if path.endswith("/runs/15/attempts/1/jobs"):
                    return httpx.Response(200, json=self.jobs)
                assert path.endswith("/runs/17/attempts/1/jobs")
                return httpx.Response(200, json=self.green_jobs)
            if path.endswith("/runs"):
                assert path.endswith("/workflows/7/runs") and "status" not in request.url.params
                assert request.url.params["branch"] == "fix/things"
                if self.moved:
                    self.api.pull["head"]["sha"] = "dd" * 20
            return await base.handle_async_request(request)

        return httpx.MockTransport(handle)


async def legacy(db, api: Github) -> Branch:
    # Seed a historical event in the original schema (no event type). GitHub provides its type.
    api.deploy = None
    await incident(db, api)
    return Branch(api)


async def test_legacy_pr_closes_only_incident(sqlite_db, github):
    branch = await legacy(sqlite_db, github)
    assert (await ci_close.run_once(branch.transport()))["closed"] == 1
    row = await card(sqlite_db)
    assert row.status == "done" and PR_URL in row.note and HEAD in row.note and SHA in row.note
    [done] = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "done")
    proof = done.data["incident"]["green_head"]
    assert proof["failed"]["run_id"] == 15 and proof["run_id"] == 17 and proof["sha"] == HEAD
    async with ci_github.client(branch.transport()) as http:
        assert not await ci_resolve.already_shipped(http, await ci_github.fetch_run(http, REPO, 15), (191,))


async def test_respect_owner_pause(sqlite_db, github):
    branch = await legacy(sqlite_db, github)
    await pause_by_owner(room="main", task_id=CARD, reason="Wait")
    assert (await ci_close.run_once(branch.transport()))["paused"] == 1
    assert (await card(sqlite_db)).status == "open"


@pytest.mark.parametrize("fields", [
    {"lease_holder": "other"}, {"fencing_token": 1}, {"owner": "owner"},
    {"pending_handoff_to": "helper"}, {"responsible": "other"}, {"waiting_reason": "pause"},
    {"project": "SIM"}, {"created_by": "developer"},
])
async def test_protect_under_lock(sqlite_db, github, fields, monkeypatch):
    branch = await legacy(sqlite_db, github)
    verify = ci_green_head.verify

    async def race(*args):
        proof = await verify(*args)
        await change(**fields)
        return proof

    monkeypatch.setattr(ci_green_head, "verify", race)
    await ci_close.run_once(branch.transport())
    assert (await card(sqlite_db)).status == "open"


@pytest.mark.parametrize("data", [{"jobs": ["deploy"]}, {"prs": [191, 192]}, {"head_sha": "broken"}])
async def test_unproven_event(sqlite_db, github, data):
    branch = await legacy(sqlite_db, github)
    [event] = await rows(sqlite_db, RoomTaskEventRow, RoomTaskEventRow.kind == "ci_failed")
    async with sqlite_db() as db:
        saved = await db.get(RoomTaskEventRow, event.id)
        saved.data = dict(saved.data, **data)
    await ci_close.run_once(branch.transport())
    assert (await card(sqlite_db)).status == "open"


@pytest.mark.parametrize(("target", "fields"), [
    ("old", {"event": "push", "head_branch": "master"}), ("old", {"event": "deployment"}),
    ("old", {"pull_requests": []}), ("old", {"run_attempt": 2}), ("old", {"head_sha": HEAD}),
    ("old", {"repository": {}}), ("old", {"workflow_id": 8}), ("old", {"conclusion": "success"}),
    ("job", {"name": "Deploy production"}), ("job", {"run_id": 99}), ("jobs", {"total_count": 2}),
    ("green_job", {"name": "different job"}), ("green_job", {"conclusion": "skipped"}),
    ("green_job", {"head_sha": SHA}), ("green_jobs", {"total_count": 2}),
    ("new", {"run_number": 7}), ("new", {"id": 14}), ("new", {"workflow_id": 99}),
    ("new", {"status": "pending"}), ("new", {"conclusion": "failure"}), ("new", {"head_sha": SHA}),
    ("new", {"head_repository": {"full_name": "fork/muai"}}), ("new", {"event": "push"}),
    ("new", {"pull_requests": [{"number": 192}]}), ("new", {"head_branch": "other"}),
    ("new", {"pull_requests": [{"number": 191}, {}]}), ("new", {"id": True}),
])
async def test_unproven(github, target, fields):
    branch = Branch(github)
    getattr(branch, target).update(fields)
    async with ci_github.client(branch.transport()) as http:
        assert not await ci_green_head.verify(http, failure(), github.pull)


def failure() -> ci_green_head.Failure:
    return ci_green_head.Failure(CARD, REPO, 191, 7, 15, 1, SHA, ("test",))


@pytest.mark.parametrize("fields", [{"number": 192}, {"merged": True}, {"state": "closed"},
                                    {"head": None}, {"base": {}}])
async def test_wrong_or_moving_pr(github, fields):
    branch = Branch(github)
    github.pull.update(fields)
    async with ci_github.client(branch.transport()) as http:
        assert not await ci_green_head.verify(http, failure(), github.pull)


@pytest.mark.parametrize("case", ["moved", "new_attempt", "truncated", "deploy"])
async def test_stale_or_incomplete(github, case):
    branch = Branch(github)
    if case == "moved":
        branch.moved = True
    elif case == "new_attempt":
        github.runs[17] = dict(branch.new, run_attempt=2, status="in_progress")
    elif case == "truncated":
        github.newest.append(branch.old)
    else:
        branch.jobs = {"total_count": 2, "jobs": [branch.job, dict(branch.job, id=92, name="deploy")]}
    async with ci_github.client(branch.transport()) as http:
        assert not await ci_green_head.verify(http, failure(), github.pull)
