"""When a failed event is tried again and when it is given up.

One counter, `events.triage_retry_count`, counts the failures of the event itself: a timeout,
a refusal, an unusable answer, an exception (counted by the retry loop). An outage of the model is nobody's fault and
costs only a pause.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

BACKOFF_MINUTES = [1, 5, 30, 120, 720]   # then dead
MAX_RETRIES = len(BACKOFF_MINUTES)
#: A dead event gets this many more tries, one a day. After that `dead` is final.
DEAD_RETRIES = 3
DEAD_PAUSE = timedelta(days=1)
JOB_PAUSE = timedelta(seconds=15)
OUTAGE_PAUSE_MIN = timedelta(seconds=30)
OUTAGE_PAUSE_MAX = timedelta(minutes=30)


def dead_until(attempts: int, now: datetime) -> datetime | None:
    """The next try of a dead event, None when it stays dead."""
    return now + DEAD_PAUSE if attempts <= MAX_RETRIES + DEAD_RETRIES else None


def after_failure(attempts: int, now: datetime) -> dict[str, Any]:
    """Columns after one more failure of an event that has already failed `attempts` times."""
    if attempts >= MAX_RETRIES:
        return {"triage_status": "dead", "triage_retry_count": attempts + 1,
                "triage_next_retry_at": dead_until(attempts + 1, now)}
    return {"triage_status": "pending", "triage_retry_count": attempts + 1,
            "triage_next_retry_at": now + timedelta(minutes=BACKOFF_MINUTES[attempts])}


def after_outage(received_at: datetime | None, now: datetime, *, job_running: bool) -> dict[str, Any]:
    """No attempt is spent. The longer an event has waited, the rarer it asks again.
    Events of one running Broker job come back together, so their pause is the same."""
    pause = JOB_PAUSE
    if not job_running:
        waited = now - received_at if received_at else timedelta()
        pause = min(OUTAGE_PAUSE_MAX, max(OUTAGE_PAUSE_MIN, waited / 10))
    return {"triage_status": "pending", "triage_next_retry_at": now + pause}
