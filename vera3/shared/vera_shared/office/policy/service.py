"""Проверка действия исполнителя: решение + запись «сработал бы» в журнал."""
from __future__ import annotations

import logging

from vera_shared.db.engine import get_session
from vera_shared.office.policy import repository as repo
from vera_shared.office.policy.action import Decision, GuardAction, GuardMode
from vera_shared.office.policy.catalog import GUARD_KEYS
from vera_shared.office.policy.evaluate import evaluate

log = logging.getLogger(__name__)


async def load_modes() -> dict[str, GuardMode]:
    async with get_session() as s:
        await repo.ensure_guards(s, GUARD_KEYS)
        return {row.guard_key: row.mode for row in await repo.guard_rows(s)}  # type: ignore[misc]


async def check_action(action: GuardAction) -> Decision:
    """GuardAction уже проверен при создании (вид, as_owner, типизированные признаки)."""
    decision = evaluate(action, await load_modes())
    if decision.hits:
        async with get_session() as s:
            await repo.insert_hits(s, action, decision.hits)
        log.info("office guard hits actor=%s action=%s keys=%s allowed=%s", action.actor,
                 action.kind, [h.guard_key for h in decision.hits], decision.allowed)
    return decision
