"""A 5xx from the Broker: an outage, or a fault of the event it was asked about.

While the Broker answers for other events, the fault is in this one and costs it an attempt,
otherwise it would be asked about every half hour forever. In an outage nobody gets an answer
and no attempt is spent.
"""
from __future__ import annotations

from time import monotonic

from brain_triage.concurrency import BATCH_MISS_ERROR, NO_CAPACITY, SERVER_FAULT
from brain_triage.retry_policy import OUTAGE_PAUSE_MAX

Result = tuple[int, str, dict | None, str | None]

_answered_at = float("-inf")


def settle(results: list[Result], batched: set[int]) -> list[Result]:
    """Replace SERVER_FAULT. An event of a batch is asked about alone first: one bad event
    must not spend the attempts of its neighbours."""
    global _answered_at
    if any(status == "done" for _, status, _, _ in results):
        _answered_at = monotonic()
    # As long as the longest pause: an event that comes back rarely still finds an answer.
    works = monotonic() - _answered_at < OUTAGE_PAUSE_MAX.total_seconds()
    out: list[Result] = []
    for event_id, status, metadata, error in results:
        if status == SERVER_FAULT:
            status = "pending" if works else NO_CAPACITY
            if works and event_id in batched:
                error = BATCH_MISS_ERROR
        out.append((event_id, status, metadata, error))
    return out
