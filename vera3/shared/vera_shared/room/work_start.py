"""What proves that the work on a card has begun. A lease given together with other cards proves nothing
(docs/office-batches.md). One rule for the stages, the counts and the intervals."""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, case, or_

BATCH = "batch"
CLAIMS = ("claimed", "rebind")  # the events that give a lease and carry the id of its batch
REPORT = "progress"
#: a session marks the start and the end of its own run in an event that is no report
RUN_NOTE, RUN = "metadata_updated", "session_run"


def confirms_start(event: Any) -> Any:
    """SQL condition: a report, or the recorded start of a run of the session."""
    return or_(event.kind == REPORT, and_(event.kind == RUN_NOTE, event.data[RUN]["state"].as_string() == "start"))


def start_marks(event: Any) -> tuple[Any, ...]:
    """SQL columns `intervals` needs to tell reserve, holding and a recorded run apart."""
    return (event.fencing_token, case((event.kind.in_(CLAIMS), event.data[BATCH].as_string())).label("batch"),
            confirms_start(event).label("confirmed"),
            case((event.kind == RUN_NOTE, event.data[RUN]["state"].as_string())).label("run"),
            case((event.kind == REPORT, event.data["broker_run"]["work"])).label("work"))
