"""Claude agent-git checkpoints cross a run boundary, never a release boundary."""
from __future__ import annotations

import pytest
from test_office_broker_publication import (  # noqa: F401
    BRANCH,
    PR_URL,
    SHA,
    _grant,
    _running,
    _task,
    env,
    opened,
)
from test_office_broker_restart import CARD, SESSION, _due, _next_loop, _rows
from vera_shared.office.executors import broker_checkpoint, broker_runs
from vera_shared.office.executors.broker_checkpoint import CHECKPOINT, SAVED
from vera_shared.office.executors.broker_pr import PullRequest
from vera_shared.office.executors.broker_progress import UNCONFIRMED

pytestmark = pytest.mark.asyncio
ORIGIN = "a" * 40
END = "c" * 40


@pytest.fixture
def remote(monkeypatch):
    refs = {BRANCH: SHA}

    async def lookup(pub):
        if refs.get(pub["branch"]) is None:
            return "unknown"
        return "confirmed" if refs.get(pub["branch"]) == pub["head_sha"] else "other_commit"

    monkeypatch.setattr(broker_checkpoint, "look_up_branch", lookup)
    monkeypatch.setattr(broker_runs, "look_up_branch", lookup)
    return refs


def _publish(broker, rid=101, *, start=ORIGIN, head=SHA, base=None, error=None, branch=BRANCH):
    broker.emit(rid, "workspace.ready", project_key="office", head_sha=start,
                branch="main" if rid == 101 else BRANCH)
    broker.emit(rid, "session.assigned", session_id=SESSION)
    pub = {"project_key": "office", "branch": branch, "head_sha": head, "base_sha": base or start, "files": 1}
    broker.emit(rid, "workspace.publishing", **pub)
    broker.emit(rid, "workspace.published", **pub, error_class=error)


@pytest.mark.parametrize("error", [None, UNCONFIRMED])
async def test_checkpoint_resumes_once_and_reviews_the_whole_branch(
        sqlite_db, env, monkeypatch, remote, error):  # noqa: F811
    ex, broker = await _running(sqlite_db)
    reviewed = []

    async def review(pub, target, task, replaces):
        reviewed.append((pub["branch"], target, pub["base_sha"], pub["head_sha"]))
        return PullRequest(PR_URL)

    monkeypatch.setattr(broker_runs, "open_pull_request", review)
    fence = ex.runs[CARD].fencing
    _publish(broker, error=error)
    broker.emit(101, "run.failed", error_class=CHECKPOINT)
    await ex.pump()
    assert not reviewed and ex.runs[CARD].fencing == fence
    broker.lose_answer = True
    await ex.pump()
    first, saved = broker.submitted
    assert (saved.base_branch, saved.base_sha, saved.session_id) == (BRANCH, SHA, SESSION)
    assert saved.prompt == SAVED + first.prompt
    assert saved.idempotency_key == first.idempotency_key + ":again1"
    assert (saved.model, saved.account_id) == (first.model, first.account_id)
    await ex.stop()
    broker.lose_answer = False
    ex = await _next_loop(broker)
    await _due(ex)
    assert len(broker.submitted) == 2 and ex.runs[CARD].run_id == 102
    assert [(row[1], row[3]) for row in await _rows(sqlite_db)] == [(101, True), (102, False)]
    remote[BRANCH] = END
    _publish(broker, 102, start=SHA, head=END)
    broker.emit(102, "run.completed", final_text="done")
    await ex.pump()
    await ex.pump()
    assert reviewed == [(BRANCH, "main", ORIGIN, END)]
    assert len(broker.submitted) == 2


@pytest.mark.parametrize("problem", ["unknown", "moved", "origin", "foreign", "denied", "short", "failed"])
async def test_no_resume_or_pr_for_unverified_checkpoint(
        sqlite_db, env, remote, opened, problem):  # noqa: F811
    ex, broker = await _running(sqlite_db)
    if problem == "denied":
        await _grant("claude-duet")
    if problem == "unknown":
        remote.clear()
    if problem == "moved":
        remote[BRANCH] = END
    if problem == "foreign":
        remote["office/office/run-999"] = SHA
    if problem == "short":
        remote[BRANCH] = "abc1234"
    error = {"unknown": UNCONFIRMED, "failed": "workspace_base_moved"}.get(problem)
    _publish(broker, base=END if problem == "origin" else ORIGIN, error=error,
             branch="office/office/run-999" if problem == "foreign" else BRANCH,
             head="abc1234" if problem == "short" else SHA)
    broker.emit(101, "run.failed", error_class=CHECKPOINT)
    await ex.pump()
    await ex.pump()
    assert len(broker.submitted) == 1 and not opened
    assert (await _task(sqlite_db)).status == "blocked"


@pytest.mark.parametrize("problem", ["wrong_start", "wrong_parent", "cancelled", "changed_head", "unfinished"])
async def test_continuation_must_finish_on_the_verified_commit(
        sqlite_db, env, remote, opened, problem):  # noqa: F811
    ex, broker = await _running(sqlite_db)
    _publish(broker)
    broker.emit(101, "run.failed", error_class=CHECKPOINT)
    await ex.pump()
    await ex.pump()
    assert len(broker.submitted) == 2 and not opened
    if problem != "changed_head":
        remote[BRANCH] = END
    _publish(broker, 102, start=ORIGIN if problem == "wrong_start" else SHA,
             head=END, base=ORIGIN if problem == "wrong_parent" else SHA)
    broker.emit(102, "run.cancelled" if problem == "cancelled" else "run.completed",
                final_text="не выполнено" if problem == "unfinished" else "done")
    await ex.pump()
    assert not opened and (await _task(sqlite_db)).status == "blocked"


async def test_second_shutdown_and_verification_without_another_commit(
        sqlite_db, env, remote, opened):  # noqa: F811
    ex, broker = await _running(sqlite_db)
    _publish(broker)
    broker.emit(101, "run.failed", error_class=CHECKPOINT)
    await ex.pump()
    await ex.pump()
    remote[BRANCH] = END
    _publish(broker, 102, start=SHA, head=END)
    broker.emit(102, "run.failed", error_class=CHECKPOINT)
    await ex.pump()
    await ex.pump()
    first, _, last = broker.submitted
    assert not opened
    assert (last.base_branch, last.base_sha, last.checkpoint_origin) == (BRANCH, END, ORIGIN)
    assert last.prompt == SAVED + first.prompt
    assert last.idempotency_key == first.idempotency_key + ":again2"
    broker.emit(103, "workspace.ready", project_key="office", branch=BRANCH, head_sha=END)
    broker.emit(103, "workspace.published", project_key="office", base_sha=END, files=0)
    broker.emit(103, "run.completed", final_text="Проверено")
    await ex.pump()
    assert opened == [(BRANCH, "main", "t1")]


async def test_grant_revoked_between_save_and_submission(sqlite_db, env, remote, opened):  # noqa: F811
    ex, broker = await _running(sqlite_db)
    _publish(broker)
    broker.emit(101, "run.failed", error_class=CHECKPOINT)
    await ex.pump()
    await _grant("claude-duet")
    await ex.pump()
    assert not opened and len(broker.submitted) == 1
    assert ex.runs[CARD].run_id == 0


async def test_remote_confirmation_alone_cannot_override_changed_lease(
        sqlite_db, env, monkeypatch, remote, opened):  # noqa: F811
    ex, broker = await _running(sqlite_db)
    _publish(broker)
    broker.emit(101, "run.failed", error_class=CHECKPOINT)

    async def takeover(pub):
        async with sqlite_db() as db:
            from vera_shared.db.models_room import RoomTaskRow
            task = await db.get(RoomTaskRow, CARD)
            task.fencing_token += 1
            await db.commit()
        return "confirmed"

    monkeypatch.setattr(broker_checkpoint, "look_up_branch", takeover)
    await ex.pump()
    assert CARD not in ex.runs and not opened
    assert len(broker.submitted) == 1 and len(await _rows(sqlite_db)) == 1
