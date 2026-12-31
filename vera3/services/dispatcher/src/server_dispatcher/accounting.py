"""What follows a saved decision. A failure here never repeats the decision and never stops the loop."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from vera_shared.inbox.contracts import DispatcherReceipt, Row
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
Outcome = tuple[DispatcherReceipt | None, datetime, str | None]


async def record_usage(receipt: DispatcherReceipt, usage: list[Row]) -> None:
    """The decision is already committed, so a lost usage record is only a gap in the statistics."""
    results = await asyncio.gather(*(
        save_receipt("server-dispatcher", entry["job_id"], entry, agent="D1",
                     item=receipt.item_id, task_id=receipt.task_id,
                     **({"note": {"runtime": "dispatcher"}} if entry.get("runtime") == "dispatcher" else {}))
        for entry in usage
    ), return_exceptions=True)
    for error in results:
        if isinstance(error, Exception):
            log.warning("usage record lost: %s", type(error).__name__)


def outcome_of(job: asyncio.Task[Outcome]) -> Outcome:
    """The result of a finished pass. Its lease brings the input back, so a crash of the pass is only a fault."""
    if job.cancelled():
        return None, utc_naive_now(), None
    if error := job.exception():
        log.error("live pass crashed: %s", type(error).__name__)
        return None, utc_naive_now(), type(error).__name__
    return job.result()
