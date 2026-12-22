"""How long a submission may wait for the code review before PM is reminded about it.

The MCP worker looks at submissions every hour. The engine role starts only after a green CI of the SHA, so
a running or red CI is a normal wait. The facts come from the card, GitHub is not asked again.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any

from vera_shared.room.qa import LEASE, RESERVE, WORKER, next_hour

GRACE = timedelta(minutes=15)
#: The role writes this once per SHA when its CI is red and tells the developer.
RED = "ci_failed"
RED_CI = "red_ci"
LATE = "ОТК не начал проверку за 90 минут. Проверь, завершён ли CI сданного SHA и работает ли роль ОТК."
FIX = "ОТК ждёт зелёный CI. Проверь, что разработчик перезапустил его или сдаёт исправленный SHA."


def engine_on() -> bool:
    """The same variable as `room.qa.engine_on`, which comes with the QA role."""
    return os.environ.get("OFFICE_QA_ENGINE", "0").strip() == "1"


def red_sha(kind: str, agent: str, data: dict[str, Any] | None) -> str | None:
    return (data or {}).get("sha") if kind == RED and agent == WORKER else None


def step(prior: dict[str, Any]) -> str | None:
    """Text for a submission that the engine has not finished. None: the usual text of the stage."""
    if not engine_on() or prior.get("stage") != "qa_submitted":
        return None
    return FIX if prior.get(RED_CI) else LATE


def with_developer(prior: dict[str, Any]) -> bool:
    """Red CI: the developer already knows, so the card follows the usual rules of work in progress."""
    return engine_on() and prior.get("stage") == "qa_submitted" and bool(prior.get(RED_CI))


def due(prior: dict[str, Any], progress: datetime | None, *, urgent: bool) -> datetime:
    """When the wait of the current stage becomes worth a reminder."""
    stage, at = prior.get("stage"), prior["stage_at"]
    result = max(at, progress or at) + GRACE
    manual_end = at + RESERVE
    if engine_on():
        if stage == "qa_submitted" or stage == "qa_running" and prior.get("run"):
            return max(result, at + LEASE)
        if stage == "qa_fallback":
            # An expired manual review returns to the engine, which again needs a green CI.
            return max(result, manual_end + LEASE if prior.get("manual") else manual_end)
        return result
    if stage == "qa_submitted" and not urgent:
        result = max(result, next_hour(at) + GRACE)
    if stage == "qa_fallback":
        result = max(result, manual_end)
        if prior.get("manual"):
            result = max(result, (manual_end if urgent else next_hour(manual_end)) + GRACE)
    return result
