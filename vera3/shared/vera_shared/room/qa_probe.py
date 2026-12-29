"""Run a package read between two short Room transactions.

Only a top-level action owning its transaction can be retried. The first pass
authorizes the caller under the card lock, then unwinds through get_session
(rollback). The second pass repeats authorization and must request the exact
same evidence. No result is shared across actions or stored on disk.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room import qa_inventory
from vera_shared.room.qa_membership import Source
from vera_shared.room.task_errors import TaskBusy


@dataclass(frozen=True)
class Request:
    identity: tuple[Any, ...]
    repo: str
    pr: int
    source: Source
    fork: str | None
    delivered: str | None

    async def fetch(self) -> qa_inventory.Snapshot | None:
        return await qa_inventory.read(self.repo, self.pr, self.source, self.fork, self.delivered)


class _NeedRead(Exception):
    def __init__(self, request: Request):
        self.request = request


@dataclass
class _Probe:
    request: Request | None = None
    result: qa_inventory.Snapshot | None = None


_probe: ContextVar[_Probe | None] = ContextVar("qa_package_probe", default=None)


def outside_lock[**P, T](action: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    @wraps(action)
    async def run(*args: P.args, **kwargs: P.kwargs) -> T:
        # A department effect may already own a transaction with unsaved work.
        probe = None if kwargs.get("session") is not None else _Probe()
        token = _probe.set(probe)
        try:
            try:
                return await action(*args, **kwargs)
            except _NeedRead as need:
                if probe is None:
                    raise
                probe.request = need.request
            probe.result = await probe.request.fetch()
            return await action(*args, **kwargs)
        finally:
            _probe.reset(token)
    return run


def pending() -> bool:
    probe = _probe.get()
    return probe is not None and probe.request is not None


async def _version(db: AsyncSession, row: Task) -> int | None:
    return await db.scalar(select(func.max(Event.id)).where(
        Event.room == row.room, Event.task_id == row.task_id))


async def before_renewal(db: AsyncSession, row: Task) -> None:
    """Capture every committed event, including real rebinds, before our provisional rebind.

    Each pass has its own session. PostgreSQL advances the sequence even on rollback.
    """
    db.info[("qa_before_renewal", row.room, row.task_id)] = await _version(db, row)


async def read(db: AsyncSession, row: Task, repo: str, pr: int, source: Source, fork: str | None,
               delivered: str | None) -> qa_inventory.Snapshot | None:
    probe = _probe.get()
    if probe is None:
        return await qa_inventory.read(repo, pr, source, fork, delivered)
    key = ("qa_before_renewal", row.room, row.task_id)
    version = db.info.pop(key) if key in db.info else await _version(db, row)
    identity = (row.room, row.task_id, row.project, row.status, row.fencing_token, row.lease_holder,
                row.holder_instance, row.holder_epoch, version)
    request = Request(identity, repo, pr, source, fork, delivered)
    if probe.request is None:
        raise _NeedRead(request)
    if probe.request != request:
        raise TaskBusy("Состояние карточки изменилось во время сверки пакета")
    return probe.result
