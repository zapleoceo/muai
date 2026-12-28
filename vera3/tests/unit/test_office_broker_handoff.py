"""A branch may be an incomplete handoff, not a request for a release."""
from __future__ import annotations

from functools import partial

import httpx
import pytest
from test_office_broker_publication import (
    BRANCH,
    OLD,
    PR_URL,
    REPO,
    SHA,
    _owner_online,
    _requests,
    _running,
    _task,
    env,
    github,
)
from vera_shared.office.executors import broker_pr, broker_runs
from vera_shared.office.executors.broker_returns import pickup_returns

__all__ = ["env", "github"]
pytestmark = pytest.mark.asyncio
BASE = "a" * 40
HANDOFF = {"filename": "docs/handoff/2026-12-28-nightly-catalog.md", "status": "added"}
REPORT = "**Ночное обновление каталога не реализовано и не выпущено.**"


@pytest.mark.parametrize("prefix", ["", "x" * 1600 + " "])
async def test_incomplete_handoff_stays_blocked_without_pr_or_repeat(sqlite_db, env, github, monkeypatch, prefix):
    await _owner_online(monkeypatch)
    monkeypatch.setattr(broker_runs, "full_ci", lambda *_: pytest.fail("no CI hand-in"))
    monkeypatch.setenv(broker_pr.REPOS_ENV, "office=" + REPO)
    seen = []

    def compare(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"files": [HANDOFF]})

    monkeypatch.setattr(broker_runs, "open_pull_request",
                        partial(broker_pr.open_pull_request, transport=httpx.MockTransport(compare)))
    ex, broker = await _running(sqlite_db)
    original = await _task(sqlite_db)
    broker.emit(101, "workspace.ready", project_key="office", head_sha=BASE, branch="main")
    broker.emit(101, "workspace.published", project_key="office", branch=BRANCH,
                base_sha=BASE, head_sha=SHA, files=1)
    broker.emit(101, "run.completed", final_text=prefix + REPORT)
    await ex.pump()
    await ex.tick()
    task = await _task(sqlite_db)
    assert seen == [("GET", f"/repos/{REPO}/compare/{BASE}...{SHA}")]
    assert task.status == "blocked" and not task.lease_holder and not task.waiting_reason
    assert (task.title, task.next_action) == (original.title, original.next_action)
    assert "нужна доработка" in task.note
    assert (REPORT in task.note) == (not prefix)
    assert BRANCH in task.note and SHA in task.note
    assert not ex.runs and len(broker.submitted) == 1 and not await _requests(sqlite_db)
    async with sqlite_db() as db:
        state = await pickup_returns(db, "main", task.task_id)
    assert state.rework and not state.submitted and state.reworks == 1
    assert state.handed.branch == BRANCH and state.handed.sha == SHA and not state.handed.pr
    assert "docs/handoff" in state.rework_brief().remarks[0]


async def test_incomplete_rework_cannot_hand_in_an_existing_pull(github):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=OLD if len(seen) == 1 else {"files": [HANDOFF]})

    published = {"project_key": "vera3", "branch": OLD["head"]["ref"], "head_sha": SHA, "base_sha": BASE}
    pr = await broker_pr.open_pull_request(published, "main", "t1", "https://github.com/zapleo/muai/pull/4",
                                           incomplete=True, transport=httpx.MockTransport(handler))
    assert not pr.url and pr.reason == "needs_rework"
    assert seen == ["/repos/zapleo/muai/pulls/4", f"/repos/zapleo/muai/compare/{OLD['base']['sha']}...{SHA}"]


@pytest.mark.parametrize("files,incomplete,allow", [
    ([HANDOFF], False, True),
    ([{"filename": "docs/catalog.md", "status": "added"}], True, True),
    ([HANDOFF, {"filename": "src/catalog.py", "status": "modified"}], True, True),
    ([dict(HANDOFF, status="renamed", previous_filename="src/module.py")], True, True),
    ([HANDOFF], True, False),
    ([HANDOFF, dict(HANDOFF, filename="docs/handoff/notes.md", status="modified")], True, False),
    ([], True, False), ([HANDOFF] * 300, True, False), (None, True, False),
])
async def test_compare_is_shared_with_pr_review(github, files, incomplete, allow):
    seen = []

    def handler(request):
        seen.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"files": files}) if files is not None else httpx.Response(503)
        return httpx.Response(201, json={"html_url": PR_URL})

    published = {"project_key": "vera3", "branch": BRANCH, "head_sha": SHA, "base_sha": BASE}
    pr = await broker_pr.open_pull_request(published, "main", "private", incomplete=incomplete,
                                           transport=httpx.MockTransport(handler))
    assert seen == (["GET", "POST"] if allow else ["GET"])
    assert pr.url == (PR_URL if allow else None)
    assert pr.reason == (None if allow else "needs_rework")
