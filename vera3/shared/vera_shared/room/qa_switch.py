"""Who starts code reviews: the department engine or the MCP worker, by the OFFICE_QA_ENGINE switch."""
from __future__ import annotations

import re
from typing import Any

from vera_shared import flags

TRIAL = re.compile(r"\S+@[0-9a-f]{40}")


def engine_on() -> bool:
    """The one switch of the reviewer: on — the department engine starts reviews, off — the MCP worker does."""
    return _switch() == "on"


def _switch() -> str:
    return flags.mode("OFFICE_QA_ENGINE")


def engine_works() -> bool:
    """The engine may have work: all submissions, or the one named as `task_id@sha` for a trial."""
    return engine_on() or bool(TRIAL.fullmatch(_switch()))


def engine_owns(task_id: str, sha: str | None) -> bool:
    """The engine may work on events of this submission."""
    return engine_on() or engine_works() and _switch() == f"{task_id}@{sha}"


def engine_takes(task_id: str, state: str, data: dict[str, Any]) -> bool:
    """Who reviews this submission. A trial is one attempt: after it the MCP worker is in charge again."""
    return engine_owns(task_id, data.get("sha")) and (
        engine_on() or state == "qa_running" or not data.get("run"))
