"""A pending CI mail is read at once; its journal turns green only with the exact successful attempt."""
from datetime import timedelta

import pytest
from ci_mail_kit import KEY, RUN, arrive, ci_env
from ci_path_kit import change, settle, world
from office_mail_fake import SHA
from test_gmail_mark_read_exact import proven
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.office.mail_intake import ci_mark_proof, ci_pending_green
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
EXACT_KEY = f"{KEY}:{SHA}"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)
    monkeypatch.delenv("GMAIL_MARK_READ_EXACT", raising=False)
    monkeypatch.setattr(ci_pending_green, "_last", {})


async def pending(monkeypatch, **source):
    google, github, calls = await world(
        monkeypatch, "on", run=proven(RUN, status="in_progress", conclusion=None, **source))
    await arrive()
    await settle()
    # The owner has nothing to do with a run that is still going: the letter does not wait for its result.
    assert "UNREAD" not in google.labels and len(calls) == 1
    await change(OfficeMailItemRow, EXACT_KEY,
                 created_at=utc_naive_now() - ci_pending_green.INTERVAL - timedelta(seconds=1))
    return google, github, calls


async def test_exact_pending_attempt_turns_green_in_the_journal(sqlite_db, monkeypatch):
    _, github, calls = await pending(monkeypatch)
    github.runs[RUN] = proven(RUN, "success")
    await settle()
    async with get_session() as db:
        item = await db.get(OfficeMailItemRow, EXACT_KEY)
        assert item.reason == "succeeded"
        assert ci_mark_proof.valid(item.data, EXACT_KEY, item.reason)
    await settle()
    assert len(calls) == 1  # the letter is read already and is not asked about again


@pytest.mark.parametrize("change_", [
    {"run_attempt": 2}, {"repository": {"full_name": "other/repo"}},
    {"conclusion": "cancelled"}, {"conclusion": "failure"}, {"run_number": None},
])
async def test_other_results_keep_the_journal_pending(sqlite_db, monkeypatch, change_):
    _, github, calls = await pending(monkeypatch)
    github.runs[RUN] = {**proven(RUN, "success"), **change_}
    await settle()
    async with get_session() as db:
        assert (await db.get(OfficeMailItemRow, EXACT_KEY)).reason == "pending"
    assert len(calls) == 1


async def test_unlisted_scope_prevents_recheck(sqlite_db, monkeypatch):
    _, github, calls = await pending(monkeypatch)
    monkeypatch.setenv("GMAIL_MARK_READ_EXACT", "[]")
    github.runs[RUN] = proven(RUN, "success")
    count = github.calls
    await settle()
    assert github.calls == count and len(calls) == 1


async def test_real_failure_letter_after_pending_is_not_swallowed(sqlite_db, monkeypatch):
    source = {"event": "push", "head_branch": "master"}
    _, github, calls = await pending(monkeypatch, **source)
    github.runs[RUN] = proven(RUN, **source)
    await arrive(2, letter_id="def456")
    await settle()
    async with get_session() as db:
        item = await db.get(OfficeMailItemRow, EXACT_KEY)
        assert item.decision in ("notified", "card_opened")
        assert item.task_ids
    assert len(calls) == 2  # the failure went to the Office: its own letter is asked about at once
