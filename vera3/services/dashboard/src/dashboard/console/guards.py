"""Адаптер `GuardStore` к ограничителям E7 (`vera_shared.office.policy`): режимы, журнал
«сработал бы», история версий и откат. Своих правил у пульта нет."""
from __future__ import annotations

from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.agent_names import agent_name
from vera_shared.office.policy import settings
from vera_shared.office.policy.catalog import UnknownGuard

from dashboard import tasks_repo
from dashboard.console.areas import load_rules
from dashboard.console.contracts import (
    Guard,
    GuardChange,
    GuardHit,
    GuardMode,
    GuardsView,
)
from dashboard.console.journal_names import card_title
from dashboard.console.ports import GuardConflict, GuardNotFound

OWNER = "owner"
HISTORY_PER_GUARD = 20
HITS = 50


async def _titles(rows: list[dict[str, Any]]) -> dict[tuple[str, str], str | None]:
    keys = {(r["room"], r["task_id"]) for r in rows if r["room"] and r["task_id"]}
    rules = load_rules()
    async with get_session() as s:
        return {(t.room, t.task_id): card_title(t, rules) for t in await tasks_repo.tasks_by_keys(s, list(keys))}


def _hit(row: dict[str, Any], titles: dict[tuple[str, str], str | None]) -> GuardHit:
    data = row["data"] or {}
    return GuardHit(guard_key=row["guard_key"], actor=row["actor"], action=row["action"],
                    room=row["room"], task_id=row["task_id"], who=agent_name(row["actor"]) if row["actor"] else None,
                    title=titles.get((row["room"], row["task_id"])),
                    reason=str(data.get("reason") or ""), at=row["at"])


class PolicyGuardStore:
    async def view(self, before: int | None = None) -> GuardsView:
        items = [Guard(**g) for g in await settings.list_guards()]
        history = [GuardChange(guard_key=g.guard_key, **c)
                   for g in items
                   for c in await settings.guard_history(g.guard_key, HISTORY_PER_GUARD)]
        history.sort(key=lambda c: c.at, reverse=True)
        rows = await settings.list_guard_hits(limit=HITS + 1, before_id=before)
        page = rows[:HITS]
        titles = await _titles(page)
        return GuardsView(available=True, items=items, history=history, hits=[_hit(r, titles) for r in page],
                          hits_next=page[-1]["id"] if len(rows) > HITS else None)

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
