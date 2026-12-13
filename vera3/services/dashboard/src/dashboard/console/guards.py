"""Адаптер `GuardStore` к ограничителям E7 (`vera_shared.office.policy`): режимы, журнал
«сработал бы», история версий и откат. Своих правил у пульта нет."""
from __future__ import annotations

from typing import Any

from vera_shared.office.policy import settings
from vera_shared.office.policy.catalog import UnknownGuard

from dashboard.console.contracts import (
    Guard,
    GuardChange,
    GuardHit,
    GuardMode,
    GuardsView,
)
from dashboard.console.ports import GuardConflict, GuardNotFound

OWNER = "owner"
HISTORY_PER_GUARD = 20
HITS = 50


def _hit(row: dict[str, Any]) -> GuardHit:
    data = row["data"] or {}
    return GuardHit(guard_key=row["guard_key"], actor=row["actor"], action=row["action"],
                    room=row["room"], task_id=row["task_id"],
                    reason=str(data.get("reason") or ""), at=row["at"])


class PolicyGuardStore:
    async def view(self) -> GuardsView:
        items = [Guard(**g) for g in await settings.list_guards()]
        history = [GuardChange(guard_key=g.guard_key, **c)
                   for g in items
                   for c in await settings.guard_history(g.guard_key, HISTORY_PER_GUARD)]
        history.sort(key=lambda c: c.at, reverse=True)
        hits = [_hit(r) for r in await settings.list_guard_hits(limit=HITS)]
        return GuardsView(available=True, items=items, history=history, hits=hits)

    async def set_mode(self, key: str, mode: GuardMode, *, reason: str,
                       expected_version: int) -> None:
        try:
            await settings.set_guard_mode(key, mode, expected_version=expected_version,
                                          changed_by=OWNER, reason=reason)
        except settings.GuardVersionConflict as e:
            raise GuardConflict(str(e)) from e
        except UnknownGuard as e:
            raise GuardNotFound(key) from e

    async def rollback(self, key: str, to_version: int, *, reason: str,
                       expected_version: int) -> None:
        try:
            await settings.rollback_guard(key, to_version, expected_version=expected_version,
                                          changed_by=OWNER, reason=reason)
        except settings.GuardVersionConflict as e:
            raise GuardConflict(str(e)) from e
        except UnknownGuard as e:
            raise GuardNotFound(key) from e
