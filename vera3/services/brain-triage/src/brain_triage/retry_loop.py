"""Every two minutes: errors by their backoff, dead events once a day, empty events closed."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.inbox.wake import TRIAGE, try_wake
from vera_shared.timeutil import utc_naive_now

from brain_triage.retry_policy import BACKOFF_MINUTES, DEAD_RETRIES, MAX_RETRIES

log = logging.getLogger(__name__)

INTERVAL_S = 120
#: Older events are history: bringing them back would only surprise the owner. The bound also
#: lets both queries below use the received_at index.
DEAD_MAX_AGE = timedelta(days=14)
#: A media worker may still be writing the text.
EMPTY_AFTER = timedelta(minutes=10)
#: Each replica closes empty events this far back. Both stay within the received_at index.
EMPTY_FIRST_AGE = timedelta(days=14)
EMPTY_AGE = timedelta(days=1)

# Two phases, so every attempt waits its own backoff. The failure is counted in the first one,
# with the same thresholds as retry_policy.after_failure.
_SCHEDULE = text("""
    UPDATE events SET
      triage_status = CASE WHEN triage_retry_count >= :max_retries THEN 'dead' ELSE triage_status END,
      triage_retry_count = triage_retry_count + 1,
      triage_next_retry_at = CASE
        WHEN triage_retry_count >= :final THEN NULL
        WHEN triage_retry_count >= :max_retries THEN NOW() + INTERVAL '1 day'
        ELSE NOW() + ((CAST(:backoff AS int[]))[triage_retry_count + 1] || ' minutes')::interval
      END
    WHERE triage_status = 'error' AND triage_next_retry_at IS NULL
    RETURNING id, triage_status
""")
_RELEASE = text("""
    UPDATE events SET triage_status = 'pending',
      triage_started_at = NULL, triage_next_retry_at = NULL
    WHERE triage_status = 'error' AND triage_next_retry_at < NOW()
    RETURNING id
""")
_RELEASE_DEAD = text("""
    UPDATE events SET triage_status = 'pending', triage_started_at = NULL, triage_next_retry_at = NULL
    WHERE triage_status = 'dead' AND triage_next_retry_at < NOW() AND received_at > :since
    RETURNING id
""")
_CLOSE_EMPTY = text("""
    UPDATE events SET triage_status = 'done', importance = 0, triage_error = NULL,
      triage_metadata = CAST(:result AS jsonb)
    WHERE triage_status = 'pending' AND content_text = ''
      AND received_at < :before AND received_at > :since
    RETURNING id
""")


async def retry_errors() -> None:
    async with get_session() as s:
        scheduled = list((await s.execute(_SCHEDULE, {
            "max_retries": MAX_RETRIES, "final": MAX_RETRIES + DEAD_RETRIES,
            "backoff": BACKOFF_MINUTES})).mappings().all())
        released = list((await s.execute(_RELEASE)).scalars().all())
    dead = sum(row["triage_status"] == "dead" for row in scheduled)
    if scheduled or released:
        log.info("retry-loop: scheduled %d, re-pended %d, dead %d", len(scheduled) - dead, len(released), dead)


async def release_dead() -> int:
    async with get_session() as s:
        ids = list((await s.execute(_RELEASE_DEAD, {"since": utc_naive_now() - DEAD_MAX_AGE})).scalars().all())
    if ids:
        log.info("retry-loop: %d dead events get another try", len(ids))
    return len(ids)


async def close_empty(max_age: timedelta) -> int:
    """`pending` without text is never claimed: give it a final state."""
    now = utc_naive_now()
    async with get_session() as s:
        ids = list((await s.execute(_CLOSE_EMPTY, {
            "before": now - EMPTY_AFTER, "since": now - max_age,
            "result": json.dumps({"empty": True, "importance": 0})})).scalars().all())
    for event_id in ids:
        await try_wake(event_id, TRIAGE)
    if ids:
        log.info("retry-loop: %d events without text closed", len(ids))
    return len(ids)


async def _retry_failed_loop() -> None:
    empty_age = EMPTY_FIRST_AGE   # after a long stop, later passes look a day back
    while True:
        await asyncio.sleep(INTERVAL_S)
        try:
            await retry_errors()
            await release_dead()
            await close_empty(empty_age)
            empty_age = EMPTY_AGE
        except Exception as e:
            log.warning("retry-loop error: %s", e)
