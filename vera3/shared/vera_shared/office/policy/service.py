"""Проверка действия исполнителя: решение + запись «сработал бы» в журнал."""
from __future__ import annotations

import logging
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.policy import repository as repo
from vera_shared.office.policy.action import ACTION_KINDS, Decision, GuardAction, GuardMode
from vera_shared.office.policy.catalog import GUARD_KEYS
from vera_shared.office.policy.evaluate import evaluate
from vera_shared.redact import redact_secrets

log = logging.getLogger(__name__)

MAX_FACTS = 20
MAX_FACT_CHARS = 200


class InvalidAction(ValueError):
    pass


def clean_facts(facts: dict[str, Any]) -> dict[str, Any]:
    """В журнал попадают только скаляры, урезанные и без секретов."""
    if len(facts) > MAX_FACTS:
        raise InvalidAction(f"at most {MAX_FACTS} facts")
    out: dict[str, Any] = {}
    for key, value in facts.items():
        name = str(key)[:64]
        if isinstance(value, bool | int | float) or value is None:
            out[name] = value
        elif isinstance(value, str):
            out[name] = redact_secrets(value)[:MAX_FACT_CHARS]
        else:
            raise InvalidAction(f"fact {name!r} must be a scalar")
    return out


async def load_modes() -> dict[str, GuardMode]:
    async with get_session() as s:
        await repo.ensure_guards(s, GUARD_KEYS)
        return {row.guard_key: row.mode for row in await repo.guard_rows(s)}  # type: ignore[misc]


async def check_action(action: GuardAction) -> Decision:
    if action.kind not in ACTION_KINDS:
        raise InvalidAction(f"unknown action kind {action.kind!r}")
    action = GuardAction(kind=action.kind, actor=action.actor, room=action.room,
                         task_id=action.task_id, as_owner=action.as_owner,
                         facts=clean_facts(action.facts))
    decision = evaluate(action, await load_modes())
    if decision.hits:
        async with get_session() as s:
            await repo.insert_hits(s, action, decision.hits)
        log.info("office guard hits actor=%s action=%s keys=%s allowed=%s", action.actor,
                 action.kind, [h.guard_key for h in decision.hits], decision.allowed)
    return decision
