"""Revision evidence never acts as a task transition."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console import github_facts, queue_view, revision_repo, revision_sync
from dashboard.console.revision_view import evidence
from dashboard.console.task_links import Link, links
from test_inbox_dispatch import add
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.timeutil import utc_naive_now

SHA = "a" * 40
PAIR = ("muai", 1031)
PASS = {"commit_id": SHA, "body": "VERDICT: PASS", "author_association": "OWNER", "state": "COMMENTED"}


@pytest.mark.parametrize("override", [{"commit_id": "b" * 40}, {"author_association": "NONE"},
                                      {"body": "> VERDICT: PASS"}, {"state": "DISMISSED"}, {"body": "pass"}])
def test_no_false_pass(override):
    assert github_facts.verdict([{**PASS, **override}], SHA) == "pending"


def test_later_block_and_new_pass():
    blocked = {**PASS, "state": "CHANGES_REQUESTED"}
    assert github_facts.verdict([PASS, blocked], SHA) == "block"
    assert github_facts.verdict([blocked, PASS], SHA) == "pass"


def test_private_and_ambiguous():
    task = Task(personal=True, project="muai", last_progress_text="muai#1031")
    assert not links(task, None)
    task.personal = False
    task.last_progress_text = "#1031, https://github.com/other/muai/pull/12"
    assert not links(task, None)
    task.last_progress_text = "#1031 exact aaaaaaaa"
    assert links(task, None) == [Link(*PAIR, SHA[:8], inferred=True)]
    task.refs = [{"ref": "https://github.com/zapleoceo/muai/pull/19"}]
    assert len(links(task, None)) == 2


@pytest.mark.parametrize("reference", [
    "AIbroker #355",
    "aibroker#355",
    "zapleoceo/AIbroker #355",
    "https://github.com/zapleoceo/AIbroker/pull/355",
])
def test_exact_qualified_reference(reference):
    task = Task(project="muai", last_progress_text=f"{reference} exact {SHA}")
    assert links(task, None) == [Link("AIbroker", 355, SHA)]


def test_exact_ambiguous_and_project_fallback():
    task = Task(project="muai", last_progress_text=f"AIbroker#355, #355 exact {SHA}")
    assert links(task, None) == [Link("AIbroker", 355)]
    task.last_progress_text = f"AIbroker #355, #355 exact {SHA}"
    assert links(task, None) == [Link("AIbroker", 355)]
    task.last_progress_text = f"other/AIbroker #355 exact {SHA}"
    assert not links(task, None)
    task.last_progress_text = f"CI #355 exact {SHA}"
    assert links(task, None) == [Link("muai", 355, SHA, inferred=True)]
    task.last_progress_text = f"muai#355 exact {SHA}"
    assert links(task, None) == [Link("muai", 355, SHA)]


@pytest.mark.parametrize("reference,fragment", [("AIbroker #355", f"exact {SHA}"),
                                              (f"exact {SHA}", "AIbroker #355")])
def test_exact_does_not_cross_record_boundaries(reference, fragment):
    task = Task(project="muai", last_progress_text=reference, waiting_reason=fragment)
    assert links(task, None) == [Link("AIbroker", 355)]
    # Ambiguity still applies across records even when the bare reference is complete.
    task.last_progress_text = "AIbroker #355"
    task.waiting_reason = f"#355 exact {SHA}"
    assert links(task, None) == [Link("AIbroker", 355)]


@pytest.mark.asyncio
async def test_sync_and_read(sqlite_db, monkeypatch):
    task = Task(room="main", task_id="dev", project="muai", created_by="agent", status="open",
                title="Develop", responsible="Team", last_progress_text=f"muai#1031 exact {'c' * 40}")
    qa = Event(room="main", task_id="dev", kind="qa_submitted",
               data={"repo": "muai", "project": "muai", "sha": SHA, "pr": 1031})
    await add(sqlite_db, task, qa)
    monkeypatch.setattr(revision_sync, "_next", 0)
    read = AsyncMock(return_value={"sha": "b" * 40, "state": "open", "review": "pass", "ci": "success"})
    monkeypatch.setattr(github_facts, "read", read)
    await revision_sync.sync()
    read.assert_awaited_once_with(*PAIR)
    now = utc_naive_now()
    assert not await revision_repo.pending(now - timedelta(minutes=5))
    board = await queue_view.board_view(now)
    card = await queue_view.task_card("main", "dev", now)
    assert card.item.revisions == board.items[0].revisions
    assert card.item.revisions[0]["qa"] == "qa_submitted"
    assert card.item.revisions[0]["expected"] == SHA
    assert card.item.revisions[0]["changed"]
    assert card.item.responsible == "Team"
    assert read.await_count == 1
    async with sqlite_db() as db:
        row = await db.get(revision_repo.Snapshot, PAIR)
        assert evidence(Link(*PAIR, SHA), row)["changed"]
    await revision_repo.save(PAIR, now + timedelta(seconds=1), None, frozenset({("main", "dev")}))
    async with sqlite_db() as db:
        row = await db.get(revision_repo.Snapshot, PAIR)
        assert evidence(Link(*PAIR, SHA), row)["sync"] == "stale"
        assert row.facts == read.return_value
        assert (await db.get(Task, ("main", "dev"))).status == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
async def test_deploy_requires_tip_and_job(monkeypatch, event):
    from unittest.mock import Mock

    async def get(path, params=None):
        if path.endswith("branches/master"):
            return Mock(json=lambda: {"commit": {"sha": SHA}})
        if "/compare/" in path:
            return Mock(json=lambda: {"behind_by": 0})
        assert path.endswith("/actions/workflows/deploy.yml/runs") and "event" not in params
        run = {"head_branch": "master", "head_sha": SHA, "event": event, "path": ".github/workflows/deploy.yml",
               "status": "completed", "conclusion": "success", "run_number": 5, "run_attempt": 2, "id": 97}
        old = {**run, "event": "push", "run_number": 4, "id": 96, "conclusion": "failure"}
        unrelated = {**run, "head_sha": "b" * 40, "run_number": 6, "id": 98}
        background = {**run, "event": "workflow_dispatch", "id": 99, "run_number": 7,
                      "display_title": "Full tests of master", "conclusion": "failure"}
        superseded = {**background, "id": 100, "run_number": 8, "status": "pending",
                      "display_title": "Superseded background dispatch"}
        return Mock(json=lambda: {"workflow_runs": [superseded, background, old, unrelated, run]})

    monkeypatch.setattr(github_facts.github, "_get", get)
    jobs = AsyncMock(return_value=[{"name": "deploy", "conclusion": "skipped"}])
    monkeypatch.setattr(github_facts.github, "jobs_of", jobs)
    pull = {"landing": "", "merge_commit_sha": "c" * 40}
    assert (await github_facts._release("muai", pull))["release"] == "merged"
    jobs.return_value[0]["conclusion"] = "success"
    deployed = await github_facts._release("muai", pull)
    assert (deployed["release"], deployed["deploy_run"]) == ("deployed", 97)
    assert deployed["merge_sha"] == pull["merge_commit_sha"]
    pull["landing"] = "reverted"
    assert await github_facts._release("muai", pull) == {"release": "unverified"}
    pull[github_facts.qa_landing.LANDING_REVERT] = "e" * 40
    assert await github_facts._release("muai", pull) == {"release": "unverified", "revert_sha": "e" * 40}


@pytest.mark.asyncio
async def test_historical_deploy_is_visible_without_a_fresh_receipt(sqlite_db):
    now = utc_naive_now()
    await revision_repo.save(PAIR, now, {"sha": SHA, "state": "merged", "release": "deployed",
                                        "merge_sha": "b" * 40, "deploy_run": 97}, frozenset())
    await revision_repo.save(PAIR, now + timedelta(seconds=1),
                             {"sha": SHA, "state": "merged", "release": "running"}, frozenset())
    async with sqlite_db() as db:
        snap = await db.get(revision_repo.Snapshot, PAIR)
    assert snap.facts["release"] == "deployed"
    assert "merge_sha" not in snap.facts
