"""Сданный PR серверного исполнителя: сервер сам забирает его из очереди выпуска."""
from __future__ import annotations

import logging

from sqlalchemy import or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release.cards import lease
from vera_shared.office.auto_release.config import known
from vera_shared.office.auto_release.pulls import deployed_pulls
from vera_shared.office.auto_release.queue import last_hand_in, releasable, return_remarked, waits
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_instructions import PROPOSED
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.room import qa, release_queue
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_store import _locked
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)


async def _take(task_id: str) -> None:
    async with get_session() as s:
        row = await _locked(s, ACCESS_ROOM, task_id)
        if row is None or not waits(row) or PROPOSED in (row.note or ""):
            return  # патч сначала нужно применить и сдать новым SHA
        past = await pickup_returns(s, row.room, row.task_id)
        if not release_queue.queued(row) and not (past.submitted and await last_hand_in(s, row.room, row.task_id)):
            return  # отпустил её уже не серверный исполнитель, например сам выпуск с остатком работы
        pull = known(past.handed.pr) if past.handed and past.by_broker else None
        if pull is None or (row.task_id, *pull) in await deployed_pulls(s, row.room, {row.task_id}):
            return
        if not await releasable(s, row) or await return_remarked(s, row):
            return
        await qa._guard(s, row)
        if not await attestation_for(s, row.room, row.task_id):
            await lease(s, row, pull, f"Выпуск PR #{pull[1]} ведёт сервер")


async def sweep() -> None:
    """Сбой одной карточки не мешает остальным."""
    async with get_session() as s:
        queued = list(await s.scalars(select(Task.task_id).where(
            Task.room == ACCESS_ROOM, Task.status == "blocked", Task.lease_holder.is_(None),
            # без причины ожидания лежит сдача проекта, CI которого серверный исполнитель не ждёт
            or_(Task.waiting_reason.is_(None),
                Task.waiting_reason.startswith(release_queue.QUEUE_MARK, autoescape=True))).order_by(Task.updated_at)))
    for task_id in queued:
        try:
            await _take(task_id)
        except TaskBusy as exc:
            log.info("card %s is not taken for release: %s", task_id, exc)
        except Exception as exc:
            log.warning("card %s is not taken for release: %s", task_id, type(exc).__name__)
