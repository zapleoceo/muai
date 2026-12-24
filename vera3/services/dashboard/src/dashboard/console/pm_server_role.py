"""PM as a role of the department engine. Registered in `dashboard.app`, works only with PM_ENGINE=on."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, TypeVar

from vera_shared.llm.agent_registry import CATALOG
from vera_shared.office import pm_engine

from dashboard.console import pm_brief_role, pm_questions
from dashboard.console.department import roles, sending

_WORK: dict[str, Any] = {pm_brief_role.BRIEF: pm_brief_role, pm_questions.QUESTION: pm_questions}

Step = TypeVar("Step")


def _while_on(step: Step) -> Step:
    """Check the switch once more in the transaction that writes the result. Turned off: nothing is written."""
    if not isinstance(step, (roles.Done, roles.Fail)):
        return step
    write = step.effect

    async def effect() -> None:
        if not pm_engine.enabled():
            raise sending.Superseded
        if write:
            await write()

    return replace(step, effect=effect)


async def prepare(event: dict[str, Any]) -> roles.Request | roles.Done | roles.Fail | roles.Wait:
    return _while_on(await _WORK[event["kind"]].prepare(event))


async def apply(event: dict[str, Any], answer: roles.Answer) -> roles.Done | roles.Fail | roles.Again | roles.Wait:
    return _while_on(await _WORK[event["kind"]].apply(event, answer))


async def _on_quota(event: dict[str, Any], _until: datetime) -> None:
    if event["kind"] == pm_questions.QUESTION and pm_engine.enabled():
        await pm_questions.on_quota(event)


async def intake() -> None:
    """Questions first: an executor is blocked until the answer."""
    await pm_questions.intake()
    await pm_brief_role.intake()


ROLE = roles.Role(id=pm_engine.PM, title=CATALOG[pm_engine.PM][0], queue=CATALOG[pm_engine.PM][2],
                  prepare=prepare, apply=apply, enabled=pm_engine.enabled, intake=intake,
                  on_quota=_on_quota)
