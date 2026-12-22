"""PM as a role of the department engine. Registered in `dashboard.app`, works only with PM_ENGINE=on."""
from __future__ import annotations

from typing import Any

from vera_shared.llm.agent_registry import CATALOG
from vera_shared.office import pm_engine

from dashboard.console import pm_brief_role, pm_questions
from dashboard.console.department import roles

_WORK: dict[str, Any] = {pm_brief_role.BRIEF: pm_brief_role, pm_questions.QUESTION: pm_questions}


async def prepare(event: dict[str, Any]) -> roles.Request | roles.Done | roles.Fail | roles.Wait:
    return await _WORK[event["kind"]].prepare(event)


async def apply(event: dict[str, Any], answer: roles.Answer) -> roles.Done | roles.Fail | roles.Again | roles.Wait:
    return await _WORK[event["kind"]].apply(event, answer)


async def intake() -> None:
    """Questions first: an executor is blocked until the answer."""
    await pm_questions.intake()
    await pm_brief_role.intake()


ROLE = roles.Role(id=pm_engine.PM, title=CATALOG[pm_engine.PM][0], queue=CATALOG[pm_engine.PM][2],
                  prepare=prepare, apply=apply, enabled=pm_engine.enabled, intake=intake)
