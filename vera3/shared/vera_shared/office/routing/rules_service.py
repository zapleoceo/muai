"""Запись правил маршрутизации: новой версией, с автором и причиной, под блокировкой
политики (policy_lock), чтобы смена правила сериализовалась с идущим office_accept."""
from __future__ import annotations

import re

from vera_shared.db.engine import get_session
from vera_shared.office.registry.tiers import UNRANKED
from vera_shared.office.routing import policy_repo

TASK_TYPE_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
TIER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


async def set_routing_rule(*, task_type: str, candidates: list[str], changed_by: str,
                           reason: str) -> int:
    tiers = [t.strip() for t in candidates if t.strip()]
    if not TASK_TYPE_RE.match(task_type):
        raise ValueError(f"bad task_type {task_type!r}")
    if not tiers or len(set(tiers)) != len(tiers) or UNRANKED in tiers or not all(
            TIER_RE.match(t) for t in tiers):
        raise ValueError("candidates must list distinct tiers")
    if not changed_by.strip() or len(changed_by) > 64 or not reason.strip():
        raise ValueError("changed_by and reason are required for every rule change")
    async with get_session() as s:
        version = await policy_repo.append_rule(s, task_type=task_type, candidates=tiers,
                                                changed_by=changed_by.strip(),
                                                reason=reason.strip())
        await s.commit()
    return version
