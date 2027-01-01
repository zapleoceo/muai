"""An orphan CI failure gains its original card and green proof without another assignment."""
from datetime import timedelta

import pytest
from ci_mail_kit import KEY, RUN, arrive, ci_env
from ci_path_kit import change, pr_card, settle, world
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import audit
from office_mail_fake import SHA, run_body
from sqlalchemy import func, select
from test_gmail_mark_read_exact import exact
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import event_repo
from vera_shared.office.mail_intake import ci_mark_proof, ci_pending_green
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
EXACT_KEY = f"{KEY}:{SHA}"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)
    monkeypatch.setattr(ci_pending_green, "_last", {})
    exact(monkeypatch)


async def orphan(monkeypatch, *, copy=False):
    google, github, calls = await world(monkeypatch, "on")
    await arrive()
    if copy:
        await arrive(2, "def456")
    await settle()
    receipt = await st.find(event_repo.RECEIPT, "1")
    assert receipt["ci_reason"] == "branch_without_card" and not receipt["task_ids"]
    assert not calls and "UNREAD" in google.labels
    await change(OfficeMailItemRow, EXACT_KEY,
                 created_at=utc_naive_now() - ci_pending_green.INTERVAL - timedelta(seconds=1))
    await pr_card(held=False)
    await change(RoomTaskRow, ("main", "active-pr"), project="muai", status="done")
    github.attempts[RUN, 1] = run_body(RUN)
    github.runs[RUN] = github.newest = run_body(RUN, "success", attempt=2)
    return google, github, calls


async def test_green_rerun_repairs_receipt_and_links_shipped_card(sqlite_db, monkeypatch):
    google, github, calls = await orphan(monkeypatch, copy=True)
    await settle()
    receipt = await st.find(event_repo.RECEIPT, "1")
    assert (receipt["ci_key"], receipt["ci_reason"], receipt["task_ids"]) == (
        EXACT_KEY, "superseded_by_green", ["active-pr"])
    duplicate = await st.find(event_repo.RECEIPT, "2")
    assert duplicate["task_ids"] == ["active-pr"] and duplicate["ci_reason"] == "superseded_by_green"
    async with get_session() as db:
        item = await db.get(OfficeMailItemRow, EXACT_KEY)
        assert item.task_ids == ["active-pr"] and ci_mark_proof.valid(item.data, EXACT_KEY, item.reason)
        assert await db.scalar(select(func.count()).select_from(RoomTaskRow)) == 1
        assert await db.scalar(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "ci_failed")) == 0
    seen = github.calls
    await settle()
    assert github.calls == seen and len(calls) == 1 and "UNREAD" not in google.labels
    assert [row.args["result"] for row in await audit()] == ["marked"]


@pytest.mark.parametrize("changes", [
    {"conclusion": "failure"}, {"status": "in_progress", "conclusion": None},
    {"head_sha": "cd" * 20}, {"workflow_id": 8}, {"head_branch": "another"},
    {"repository": {"full_name": "other/repo"}}, {"run_number": None},
])
async def test_unproven_rerun_keeps_original_receipt(sqlite_db, monkeypatch, changes):
    google, github, calls = await orphan(monkeypatch)
    github.runs[RUN] = github.newest = {**github.runs[RUN], **changes}
    await settle()
    receipt = await st.find(event_repo.RECEIPT, "1")
    assert receipt["ci_reason"] == "branch_without_card" and not receipt["task_ids"]
    assert not calls and "UNREAD" in google.labels


@pytest.mark.parametrize("mode", ["off", "dry"])
async def test_scope_and_disabled_modes_do_not_recheck_orphans(sqlite_db, monkeypatch, mode):
    _, github, calls = await orphan(monkeypatch)
    seen = github.calls
    monkeypatch.setenv("GMAIL_MARK_READ_EXACT", "[]")
    await settle()
    exact(monkeypatch)
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", mode)
    await settle()
    assert github.calls == seen and not calls


@pytest.mark.parametrize("problem", ["missing_jobs", "rate_limit", "unavailable", "no_latest"])
async def test_provider_trouble_does_not_repair_receipt(sqlite_db, monkeypatch, problem):
    _, github, calls = await orphan(monkeypatch)
    if problem == "missing_jobs":
        github.no_jobs = True
    elif problem == "rate_limit":
        github.limited = True
    elif problem == "no_latest":
        github.newest = None
    else:
        github.broken.add(RUN)
    await settle()
    receipt = await st.find(event_repo.RECEIPT, "1")
    assert receipt["ci_reason"] == "branch_without_card" and not calls


async def test_later_failed_run_prevents_using_earlier_green_rerun(sqlite_db, monkeypatch):
    _, github, calls = await orphan(monkeypatch)
    github.newest = run_body(RUN + 1)
    await settle()
    receipt = await st.find(event_repo.RECEIPT, "1")
    assert receipt["ci_reason"] == "branch_without_card" and not calls


async def test_without_exact_pilot_already_read_letter_is_not_sent_again(sqlite_db, monkeypatch):
    monkeypatch.delenv("GMAIL_MARK_READ_EXACT")
    google, github, calls = await orphan_without_pilot(monkeypatch)
    await settle()
    receipt = await st.find(event_repo.RECEIPT, "1")
    assert receipt["ci_reason"] == "superseded_by_green" and len(calls) == 1
    assert "UNREAD" not in google.labels and github.calls > 4


async def orphan_without_pilot(monkeypatch):
    google, github, calls = await world(monkeypatch, "on")
    await arrive()
    await settle()
    assert len(calls) == 1
    await change(OfficeMailItemRow, EXACT_KEY,
                 created_at=utc_naive_now() - ci_pending_green.INTERVAL - timedelta(seconds=1))
    github.attempts[RUN, 1] = run_body(RUN)
    github.runs[RUN] = github.newest = run_body(RUN, "success", attempt=2)
    return google, github, calls
