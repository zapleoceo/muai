"""Настройки ограничителей для пульта: режим с версией, кто/что/почему, история, откат."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.policy import repository as repo
from vera_shared.office.policy.action import MODES, GuardMode
from vera_shared.office.policy.catalog import CATALOG, GUARD_KEYS, guard_spec
from vera_shared.text_limits import MAX_TEXT_CHARS

MAX_REASON = MAX_TEXT_CHARS
MAX_LIST = 200


class GuardVersionConflict(Exception):
    def __init__(self, key: str, current: int) -> None:
        super().__init__(f"{key}: version is {current}, reload and retry")
        self.current = current


class InvalidChange(ValueError):
    pass


def _check(mode: str, changed_by: str, reason: str) -> None:
    if mode not in MODES:
        raise InvalidChange(f"mode must be one of {MODES}")
    if not changed_by.strip() or len(changed_by) > 64:
        raise InvalidChange("changed_by is required (≤64 chars)")
    if not reason.strip() or len(reason) > MAX_REASON:
        raise InvalidChange(f"reason is required (≤{MAX_REASON} chars)")


def _guard_view(row: Any) -> dict[str, Any]:
    spec = guard_spec(row.guard_key)
    return {"guard_key": row.guard_key, "title": spec.title, "why": spec.why,
            "mode": row.mode, "enforceable": spec.enforceable, "version": row.version, "changed_by": row.changed_by,
            "reason": row.reason, "updated_at": row.updated_at.isoformat()}


async def list_guards() -> list[dict[str, Any]]:
    async with get_session() as s:
        await repo.ensure_guards(s, GUARD_KEYS)
        rows = {r.guard_key: r for r in await repo.guard_rows(s)}
    return [_guard_view(rows[spec.key]) for spec in CATALOG]


async def set_guard_mode(key: str, mode: GuardMode, *, expected_version: int,
                         changed_by: str, reason: str,
                         rollback_of: int | None = None) -> dict[str, Any]:
    """Optimistic lock: правка по устаревшей версии — GuardVersionConflict."""
    spec = guard_spec(key)
    _check(mode, changed_by, reason)
    if mode == "enforce" and not spec.enforceable:
        raise InvalidChange(f"{key} is observe-only until a trusted adapter enforces it")
    async with get_session() as s:
        await repo.ensure_guards(s, (key,))
        row = await repo.guard_for_update(s, key)
        assert row is not None
        if row.version != expected_version:
            raise GuardVersionConflict(key, row.version)
        await repo.apply_change(s, row, mode, changed_by=changed_by, reason=reason,
                                rollback_of=rollback_of)
        await s.refresh(row)
        return _guard_view(row)


async def rollback_guard(key: str, to_version: int, *, expected_version: int,
                         changed_by: str, reason: str) -> dict[str, Any]:
    """Откат — новая версия с режимом версии to_version; история не переписывается."""
    guard_spec(key)
    async with get_session() as s:
        target = await repo.change_at(s, key, to_version)
    if target is None:
        raise InvalidChange(f"{key} has no version {to_version}")
    return await set_guard_mode(key, target.mode, expected_version=expected_version,  # type: ignore[arg-type]
                                changed_by=changed_by, reason=reason, rollback_of=to_version)


async def guard_history(key: str, limit: int = 50) -> list[dict[str, Any]]:
    guard_spec(key)
    async with get_session() as s:
        rows = await repo.changes(s, key, min(max(limit, 1), MAX_LIST))
    return [{"version": r.version, "mode": r.mode, "prev_mode": r.prev_mode,
             "changed_by": r.changed_by, "reason": r.reason, "rollback_of": r.rollback_of,
             "at": r.at.isoformat()} for r in rows]


async def list_guard_hits(key: str | None = None, since: datetime | None = None,
                          limit: int = 50, before_id: int | None = None) -> list[dict[str, Any]]:
    if key is not None:
        guard_spec(key)
    async with get_session() as s:
        rows = await repo.hits(s, key, since, min(max(limit, 1), MAX_LIST), before_id)
    return [{"id": r.id, "guard_key": r.guard_key, "mode": r.mode, "room": r.room,
             "task_id": r.task_id, "actor": r.actor, "action": r.action,
             "would_block": r.would_block, "data": r.data, "at": r.at.isoformat()}
            for r in rows]
