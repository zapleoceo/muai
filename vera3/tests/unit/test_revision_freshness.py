"""Board and detail must agree on whether GitHub evidence is current."""
from datetime import datetime, timedelta

import pytest
from dashboard.console import revision_view
from dashboard.console.task_links import Link
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room.task_attention import _pipeline

NOW = datetime(2026, 12, 28, 9)
SHA = "a" * 40
LINK = Link("muai", 17, SHA)


def snapshot(checked):
    return Snapshot(repo=LINK.repo, number=LINK.number, checked=checked, attempted=checked, facts={
        "sha": SHA, "state": "open", "ci": "running", "ci_run": 42,
        "ci_activity": {"status": "in_progress", "updated_at": checked.isoformat() + "Z"},
    })


def test_failed_refresh_keeps_history_without_live_ci():
    row = snapshot(NOW - timedelta(minutes=3))
    row.attempted = NOW
    detail = revision_view.evidence(LINK, row, now=NOW)
    assert detail["sync"] == "stale"
    assert detail["checked"] == "2026-12-28T08:57:00Z"
    assert detail["ci_run"] == 42
    assert _pipeline(row, NOW, SHA, None) is None


@pytest.mark.parametrize(("age", "sync"), [(900, "fresh"), (901, "stale"), (1199, "stale"), (-1, "stale")])
def test_confirmation_window(age, sync):
    row = snapshot(NOW - timedelta(seconds=age))
    assert revision_view.evidence(LINK, row, now=NOW)["sync"] == sync
    assert (_pipeline(row, NOW, SHA, None) is not None) == (sync == "fresh")


def test_initial_attempt_and_recovery_on_same_sha():
    assert revision_view.evidence(LINK, None, now=NOW)["sync"] == "pending"
    row = Snapshot(repo=LINK.repo, number=LINK.number, attempted=NOW - timedelta(minutes=4))
    assert revision_view.evidence(LINK, row, now=NOW)["sync"] == "error"
    assert _pipeline(row, NOW, SHA, None) is None
    row = snapshot(NOW - timedelta(minutes=3))
    row.attempted = NOW - timedelta(minutes=1)
    assert revision_view.evidence(LINK, row, now=NOW)["sync"] == "stale"
    row.attempted = row.checked = NOW
    assert revision_view.evidence(LINK, row, now=NOW)["sync"] == "fresh"
    assert _pipeline(row, NOW, SHA, None)[0] == "check"


def test_old_head_cannot_show_live_ci_for_new_revision():
    row = snapshot(NOW)
    new_link = Link(LINK.repo, LINK.number, "b" * 40)
    assert revision_view.evidence(new_link, row, now=NOW)["changed"] is True
    assert _pipeline(row, NOW, new_link.expected, None) is None
