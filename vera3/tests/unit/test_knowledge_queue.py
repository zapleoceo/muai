"""vera_shared.knowledge.queue — ключ, вид изменения, приоритет, повтор и курсор."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.knowledge.queue import (
    MAX_ATTEMPTS,
    Change,
    Cursor,
    QueueStatus,
    SourceRef,
    advance,
    after_failure,
    classify_change,
    priority,
    queue_key,
    revision_of,
)

NOW = datetime(2026, 12, 24, 3, 0)
REF = SourceRef("telegram", "dima", "123", "r1")


def test_same_revision_same_key_and_account_matters():
    assert queue_key(REF) == queue_key(SourceRef(" telegram", "dima ", "123", "r1"))
    assert queue_key(REF) != queue_key(SourceRef("telegram", "vera", "123", "r1"))
    assert queue_key(REF) != queue_key(SourceRef("telegram", "dima", "123", "r2"))
    assert queue_key(SourceRef("gmail", None, "1", "r")) == queue_key(SourceRef("gmail", "", "1", "r"))


def test_revision_of_content():
    assert revision_of("a") == revision_of("a")
    assert revision_of("a") != revision_of("b")


def test_classify_new_changed_repeat_retracted():
    assert classify_change(None, REF, retracted=False) is Change.NEW
    assert classify_change("r1", REF, retracted=False) is None
    assert classify_change("r0", REF, retracted=False) is Change.CHANGED
    assert classify_change("r1", REF, retracted=True) is Change.RETRACTED
    assert classify_change("r1", REF, retracted=True, seen_retracted=True) is None
    assert classify_change(None, REF, retracted=True) is None
    assert classify_change("r1", REF, retracted=False, seen_retracted=True) is Change.NEW


def test_priority_order():
    old = NOW - timedelta(days=400)
    retract = priority(Change.RETRACTED, importance=0, decision=False, occurred_at=old, now=NOW)
    decision = priority(Change.NEW, importance=1, decision=True, occurred_at=old, now=NOW)
    fresh = priority(Change.NEW, importance=1, decision=False, occurred_at=NOW, now=NOW)
    stale = priority(Change.NEW, importance=1, decision=False, occurred_at=old, now=NOW)
    assert retract < decision < fresh < stale
    assert priority(Change.NEW, importance=99, decision=True, occurred_at=NOW, now=NOW) >= 1


def test_failure_retries_then_fails_with_reason():
    first = after_failure(0, "timeout", NOW)
    assert first.status is QueueStatus.PENDING and first.attempts == 1
    assert first.retry_at == NOW + timedelta(minutes=5)
    later = after_failure(3, "timeout", NOW)
    assert later.retry_at == NOW + timedelta(minutes=40)
    last = after_failure(MAX_ATTEMPTS - 1, "model refused", NOW)
    assert last.status is QueueStatus.FAILED and last.retry_at is None and last.reason == "model refused"


def test_cursor_covers_whole_archive_and_never_goes_back():
    start = Cursor()
    ancient = datetime(2019, 1, 1)
    assert start.after(ancient, 1)
    moved = advance(start, [(ancient, 5), (ancient, 2), (datetime(2020, 1, 1), 1)])
    assert moved == Cursor(datetime(2020, 1, 1), 1)
    assert advance(moved, [(ancient, 99)]) == moved
    assert advance(moved, []) == moved
