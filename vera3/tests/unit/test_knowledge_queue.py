"""vera_shared.knowledge.queue — ключ, вид изменения, приоритет, повтор и курсор."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from vera_shared.knowledge.queue import (
    MAX_ATTEMPTS,
    Change,
    ChangeCursor,
    Cursor,
    EventState,
    Mutation,
    QueueStatus,
    SourceRef,
    advance,
    advance_changes,
    after_failure,
    applies,
    next_mutation,
    priority,
    queue_key,
    revision_of,
    state_after,
)

NOW = datetime(2026, 12, 24, 3, 0)
REF = SourceRef("telegram", "dima", "123", "r1")


def _ref(revision: str = "r1", account: str | None = "dima") -> SourceRef:
    return SourceRef("telegram", account, "123", revision)


def _key(ref: SourceRef, change: Change = Change.NEW, seq: int = 1) -> str:
    return queue_key(Mutation(ref, change, seq))


def test_identity_is_normalised_and_strict():
    assert _key(REF) == _key(SourceRef(" telegram", "dima ", "123", "r1"))
    assert _key(REF) != _key(_ref(account="vera"))
    assert _key(REF) != _key(_ref("r2"))
    assert SourceRef("gmail", None, "1", "r") == SourceRef("gmail", " ", "1", "r")
    assert _key(SourceRef("a", "b\x1fc", "1", "r")) != _key(SourceRef("a", "b", "c\x1f1", "r"))
    for bad in (("", "a", "1", "r"), ("s", "a", " ", "r"), ("s", "a", "1", "")):
        with pytest.raises(ValueError, match="empty"):
            SourceRef(*bad)


def test_revision_of_content():
    assert revision_of("a") == revision_of("a")
    assert revision_of("a") != revision_of("b")


def test_every_mutation_gets_its_own_key():
    steps = [("r1", False), ("r2", False), ("r1", False), ("r2", False), ("r2", True), ("r2", False)]
    state: EventState | None = None
    seen: list[Mutation] = []
    for revision, retracted in steps:
        mutation = next_mutation(state, _ref(revision), retracted=retracted)
        assert mutation is not None
        state = state_after(mutation)
        assert next_mutation(state, _ref(revision), retracted=retracted) is None
        seen.append(mutation)
    assert [m.change for m in seen] == [Change.NEW, Change.CHANGED, Change.CHANGED, Change.CHANGED,
                                        Change.RETRACTED, Change.NEW]
    assert [m.seq for m in seen] == [1, 2, 3, 4, 5, 6]
    assert len({queue_key(m) for m in seen}) == len(seen)


def test_retraction_of_unseen_event_is_nothing():
    assert next_mutation(None, REF, retracted=True) is None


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


def test_change_cursor_waits_for_uncommitted_and_never_goes_back():
    moved = advance_changes(ChangeCursor(), [1, 2, 4], safe_below=3)
    assert moved == ChangeCursor(2)
    assert advance_changes(moved, [1, 4], safe_below=3) == moved
    assert advance_changes(moved, [3, 4], safe_below=5) == ChangeCursor(4)


def test_mutations_processed_in_reverse_order_leave_the_newest():
    order = [Mutation(REF, Change.NEW, 3), Mutation(REF, Change.RETRACTED, 2), Mutation(REF, Change.NEW, 1)]
    processed, done = 0, []
    for mutation in order:
        if applies(processed, mutation):
            processed = mutation.seq
            done.append(mutation.seq)
    assert done == [3]
    assert not applies(2, Mutation(REF, Change.NEW, 1))


def test_only_explicit_transaction_rollbacks_can_retry_indefinitely():
    for reason in ("error:DeadlockDetectedError", "error:SerializationError"):
        for i in range(20):
            result = after_failure(i, reason, NOW)
            assert result.status is QueueStatus.PENDING and result.attempts == i + 1
            assert result.retry_at == NOW + timedelta(minutes=min(5 * (i + 1), 15))
    for reason in ("timeout", "error", "error:PermissionError", "bad_answer", "model_failed", "unknown"):
        assert after_failure(20, reason, NOW).status is QueueStatus.FAILED
