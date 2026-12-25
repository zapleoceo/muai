"""A 5xx from the Broker: an outage, or a fault of the event it was asked about.

It is the event's fault only when the Broker answered for another one in the same pass or after
this 5xx, and then it costs an attempt, otherwise the event would be asked about every half hour
forever. An answer from before the 5xx proves nothing: this is how every outage begins.
"""
from __future__ import annotations

from brain_triage.concurrency import BATCH_MISS_ERROR, NO_CAPACITY, SERVER_FAULT

Result = tuple[int, str, dict | None, str | None]

#: Enough for every event waiting out an outage; a forgotten one is only judged a try later.
_REMEMBERED = 10_000

_pass = 0
_answered = 0                  # the last pass with an answer
_unjudged: dict[int, int] = {}   # event id -> the pass of its 5xx that nobody has explained yet


def settle(results: list[Result], batched: set[int]) -> list[Result]:
    """Replace SERVER_FAULT. An event of a batch is asked about alone first: one bad event
    must not spend the attempts of its neighbours."""
    global _pass, _answered
    _pass += 1
    works = any(status == "done" for _, status, _, _ in results)
    out: list[Result] = []
    for event_id, status, metadata, error in results:
        before = _unjudged.pop(event_id, None)
        if status == SERVER_FAULT:
            at_fault = works or (before is not None and _answered > before)
            if not works:   # this 5xx is judged at the next try, by the answers given in between
                _unjudged[event_id] = _pass
            status = "pending" if at_fault else NO_CAPACITY
            if at_fault and event_id in batched:
                error = BATCH_MISS_ERROR
        out.append((event_id, status, metadata, error))
    if works:
        _answered = _pass
    while len(_unjudged) > _REMEMBERED:
        del _unjudged[next(iter(_unjudged))]
    return out
