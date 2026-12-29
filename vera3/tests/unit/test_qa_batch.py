"""Synthetic Room leases and GitHub trees. No repository or service is contacted."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from test_office_auto_release import MERGE, SHA, _card, _handed, _record, hub
from test_office_qa import BASE, HELD, KEY, TREE, setup_dev
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import (
    qa,
    qa_release,
    qa_submit,
    qa_take,
    qa_verdict,
    review_follow,
)
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

__all__ = ["hub"]
pytestmark = pytest.mark.asyncio
A, B, NEW, FORK = (c * 40 for c in "5678")


class GitHub:
    """A and B add different paths, NEW keeps only A."""

    def __init__(self) -> None:
        self.heads = {1: A, 2: B, 7: SHA}
        self.commits = {FORK: "", A: "a", B: "b", SHA: "ab", NEW: "a", MERGE: "a"}
        self.truncated = False
        self.offline = False

    def request(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if self.offline:
            return httpx.Response(503)
        path = request.url.path.removeprefix("/repos/zapleoceo/muai/")
        key = path.split("/")[-1]
        body: dict = {}
        if path.startswith("pulls/"):
            repo = {"full_name": "zapleoceo/muai"}
            body = {"number": int(key), "draft": False, "merged": key == "7", "merge_commit_sha": MERGE,
                    "head": {"ref": "claude/release-x" if key == "7" else "feature",
                             "sha": self.heads[int(key)], "repo": repo},
                    "base": {"ref": "master", "sha": BASE, "repo": repo}}
        elif path.startswith("compare/"):
            body = {"base_commit": {"sha": BASE}, "merge_base_commit": {"sha": FORK}, "status": "ahead"}
        elif path.startswith("git/commits/"):
            body = {"sha": key, "tree": {"sha": "0" + key[1:]}}
        elif path.startswith("git/trees/"):
            paths = next(value for sha, value in self.commits.items() if "0" + sha[1:] == key)
            body = {"sha": key, "truncated": self.truncated, "tree": [
                {"path": p, "mode": "100644", "type": "blob", "sha": p * 40} for p in "f" + paths]}
        else:
            pytest.fail(path)
        return httpx.Response(200, json=body)


@pytest.fixture
def api(monkeypatch) -> GitHub:
    github = GitHub()
    client = ci_github.client
    monkeypatch.setattr(ci_github, "client", lambda: client(httpx.MockTransport(github.request)))
    return github


async def submit(pr=2, sha=B):
    return await qa_submit.submit(**HELD, repo="muai", pr=7, sha=SHA, source_pr=pr, source_sha=sha)


async def running(pr=2, sha=B):
    result = await submit(pr, sha)
    rev, _, _ = await qa_take.start(**KEY, revision=result["revision"], ci=1, base=BASE, tree=TREE)
    return rev


async def latest(db):
    async with db() as s:
        return await qa.latest(s, await s.get(RoomTaskRow, ("main", KEY["task_id"])))


@pytest.mark.parametrize("approved", [True, False])
async def test_removed_member_cannot_get_a_verdict(sqlite_db, api, approved):
    await setup_dev(sqlite_db)
    rev = await running()
    api.heads[7] = NEW
    reply = await qa_verdict.finish(**KEY, revision=rev, approved=approved, reason="invalid")
    assert reply["status"] == "stale"
    stale = await latest(sqlite_db)
    assert stale.kind == "qa_required" and stale.data["action"] == "package_stale"
    assert stale.data["package"]["source"]["sha"] == B and stale.data["package"]["head"] == NEW
    with pytest.raises(TaskBusy):
        await qa_verdict.finish(**KEY, revision=rev, approved=True, reason="late")
    async with sqlite_db() as s:
        assert not await s.scalar(select(Event.id).where(Event.kind.in_(("qa_passed", "qa_rejected"))))


async def test_remaining_member_needs_new_review(sqlite_db, api):
    await setup_dev(sqlite_db)
    rev = await running(1, A)
    api.heads[7] = NEW
    await review_follow.again(**KEY, revision=rev, reason="moved", sha=NEW)
    event = await latest(sqlite_db)
    assert event.kind == "qa_submitted" and event.data["sha"] == NEW
    assert event.data["package"]["tree"] == "0" + NEW[1:]


async def test_manual_review_rechecks_before_loading_old_ci(sqlite_db, api):
    await setup_dev(sqlite_db)
    rev = (await submit())["revision"]
    taken = await qa_take.take(**KEY, revision=rev, reviewer="claude-duet", sha=SHA)
    api.heads[2] = NEW
    with pytest.raises(TaskBusy):
        await qa_take.assignment(**KEY, revision=taken["revision"], reviewer="dot", sha=SHA)
    assert (await latest(sqlite_db)).id == taken["revision"]
    result = await qa_take.assignment(**KEY, revision=taken["revision"], reviewer="claude-duet", sha=SHA)
    assert result["status"] == "stale" and (await latest(sqlite_db)).kind == "qa_required"


async def test_mcp_requires_source_on_first_package(sqlite_db, api, monkeypatch):
    from vera_mcp import qa_tools

    await setup_dev(sqlite_db)
    monkeypatch.setattr(qa_tools, "client_of", lambda _: "dot")
    args = {**KEY, "ctx": None, "repo": "muai", "pr": 7, "sha": SHA, "fencing_token": 1}
    with pytest.raises(TaskBusy):
        await qa_tools.room_task_qa_submit(**args)
    reply = await qa_tools.room_task_qa_submit(**args, source_pr=1, source_sha=A)
    assert reply["status"] == "qa_submitted"
    assert (await latest(sqlite_db)).data["package"]["source"]["sha"] == A


@pytest.mark.parametrize("case", ["offline", "partial", "lease", "owner", "wait"])
async def test_doubt_preserves_submission(sqlite_db, api, case):
    await setup_dev(sqlite_db)
    rev = await running()
    if case == "owner":
        await pause_by_owner(**KEY, reason="stop")
    elif case in ("lease", "wait"):
        async with sqlite_db() as s:
            row = await s.get(RoomTaskRow, ("main", KEY["task_id"]))
            if case == "lease":
                row.fencing_token += 1
                row.lease_holder = "other"
            else:
                row.waiting_until = utc_naive_now() + timedelta(hours=1)
                row.waiting_reason = "real dependency"
    api.truncated, api.offline = case == "partial", case == "offline"
    with pytest.raises(TaskBusy):
        await qa_verdict.finish(**KEY, revision=rev, approved=True, reason="ok")
    assert (await latest(sqlite_db)).id == rev


async def test_no_source_and_preexisting_removal(sqlite_db, api):
    await setup_dev(sqlite_db)
    with pytest.raises(TaskBusy):
        await qa_submit.submit(**HELD, repo="muai", pr=7, sha=SHA, batch=True)
    api.commits[SHA] = "a"
    assert (await submit())["status"] == "stale"
    assert (await latest(sqlite_db)).kind == "qa_required"


async def test_delivery_rechecks_confirmed_review(sqlite_db, api):
    await setup_dev(sqlite_db)
    rev = await running()
    passed = await qa_verdict.finish(**KEY, revision=rev, approved=True, reason="ok")
    assert passed["status"] == "qa_passed"
    receipt = {**KEY, "revision": passed["revision"], "sha": SHA, "tree": TREE, "merge": MERGE,
               "ci": 1, "deploy": 2, "probe": 200}
    result = await qa_release.delivery(**receipt)
    assert result["status"] == "stale" and await qa_release.delivery(**receipt) == result
    assert (await latest(sqlite_db)).id == passed["revision"]


@pytest.mark.parametrize("offline", [True, False])
async def test_legacy_pass_cannot_authorize_delivery_without_source(sqlite_db, api, offline):
    await setup_dev(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY["task_id"]))
        passed = await qa._write(db, row, "qa_passed", {
            "repo": "muai", "pr": 7, "project": row.project, "sha": SHA, "tree": TREE, "ci": 1}, "PASS")
        rev = passed.id
    api.offline = offline
    with pytest.raises(TaskBusy, match="отложена"):
        await qa_release.delivery(**KEY, revision=rev, sha=SHA, tree=TREE, merge=MERGE, ci=1, deploy=2, probe=200)
    assert (await latest(sqlite_db)).id == rev


async def test_legacy_release_without_binding_must_be_resubmitted(sqlite_db, api):
    await setup_dev(sqlite_db)
    rev = await running()
    async with sqlite_db() as s:
        for event in await s.scalars(select(Event).where(Event.kind.in_(("qa_running", "qa_submitted")))):
            event.data = {k: v for k, v in event.data.items() if not k.startswith("package")}
    with pytest.raises(TaskBusy):
        await qa_verdict.finish(**KEY, revision=rev, approved=True, reason="ok")
    assert (await latest(sqlite_db)).id == rev


async def test_server_release_does_not_close_missing_member(sqlite_db, hub, api):
    for task, pr, sha in (("t1", 1, A), ("t2", 2, B)):
        await _handed(sqlite_db, task)
        await _record(sqlite_db, "qa_submitted", task, fencing_token=1,
                      data={"repo": "muai", "pr": pr, "sha": sha, "project": "muai"})
    hub.pr["head"]["ref"] = "claude/release-x"
    hub.run("success")
    await hub.tick()
    await hub.tick()
    assert hub.calls == ["merge"]
    hub.deploy("success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"
    returned = await _card(sqlite_db, "t2")
    assert returned.status == "open" and "исходный PR #2" in returned.note


async def test_release_with_pinned_source_wait_has_no_qa_requirement(sqlite_db, hub, api):
    await _handed(sqlite_db)
    await _record(sqlite_db, "waiting", fencing_token=1,
                  data={"ci": {"repo": "muai", "pr": 1, "head_sha": A, "check": "test"}})
    hub.pr["head"]["ref"] = "claude/release-x"
    hub.run("success")
    await hub.tick()
    await hub.tick()
    assert hub.calls == ["merge"]
    hub.deploy("success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"
    async with sqlite_db() as s:
        assert not await s.scalar(select(Event.id).where(Event.kind.in_(qa.KINDS)))
