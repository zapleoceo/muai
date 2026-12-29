"""Сданный PR серверного исполнителя: сервер сам отдаёт его в ОТК и возвращает после отказа."""
from __future__ import annotations

import logging
import re

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release import NAME
from vera_shared.office.auto_release.cards import _return, lease
from vera_shared.office.auto_release.config import GITHUB_OWNER, rule_for
from vera_shared.office.auto_release.words import RETURN
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.room import qa, qa_submit, release_queue
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
_PULL = re.compile(rf"https://github\.com/{GITHUB_OWNER}/([\w.-]+)/pull/([1-9]\d*)")
_IN_REVIEW = ("qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_deployed")

Version = tuple[str, int, str]


async def _version(s, row: Task) -> Version | None:
    """PR и SHA, которые сдал серверный исполнитель, если этот PR выпускает сервер."""
    past = await pickup_returns(s, row.room, row.task_id)
    handed = past.handed
    found = _PULL.fullmatch(handed.pr or "") if handed and past.by_broker else None
    if not found or not handed.sha or rule_for(found[1], int(found[2])) is None:
        return None
    return found[1], int(found[2]), handed.sha


async def _take(task_id: str) -> None:
    async with get_session() as s:
        row = await _locked(s, ACCESS_ROOM, task_id)
        if row is None or not release_queue.queued(row) or (
                version := await _version(s, row)) is None:
            return
        await qa._guard(s, row)
        if not await attestation_for(s, row.room, row.task_id):
            await lease(s, row, f"PR #{version[1]} сдаётся в ОТК, выпуск ведёт сервер")


async def _submit(task_id: str) -> None:
    async with get_session() as s:
        row = await _locked(s, ACCESS_ROOM, task_id)
        if row is None or row.lease_holder != NAME or row.status not in HELD_STATUSES:
            return
        event = await qa.latest(s, row)
        if event is not None and event.kind in _IN_REVIEW and event.fencing_token == row.fencing_token:
            return
        if event is not None and event.kind == "qa_rejected" and event.fencing_token == row.fencing_token:
            # заключение с замечаниями само считается доработкой, второй раз её не засчитываем
            judged = (event.data or {}).get("review")
            await _return(s, row, f"ОТК вернул работу. {event.text}" if judged else f"{RETURN} {event.text}")
            return
        version, fence = await _version(s, row), row.fencing_token
    if version is None:
        return
    repo, pr, sha = version
    try:
        said = await qa_submit.submit(room=ACCESS_ROOM, task_id=task_id, agent=NAME, fencing_token=fence,
                                      repo=repo, pr=pr, sha=sha)
    except ValueError as exc:
        said = {"status": "refused", "reason": str(exc)}
    if said["status"] in _IN_REVIEW:
        return
    async with get_session() as s:  # этот SHA ОТК уже отклонил или карточка не для ОТК
        row = await _locked(s, ACCESS_ROOM, task_id)
        if row is not None and row.lease_holder == NAME and row.fencing_token == fence:
            await _return(s, row, f"{RETURN} ОТК не принял {sha}. {said.get('reason') or said['status']}")


async def sweep() -> None:
    """Очередь выпуска и карточки, которые сервер уже держит. Сбой одной не мешает остальным."""
    async with get_session() as s:
        queued = [row.task_id for row in await s.scalars(select(Task).where(
            Task.room == ACCESS_ROOM, Task.status == "blocked", Task.lease_holder.is_(None),
            Task.waiting_reason.startswith(release_queue.QUEUE_MARK, autoescape=True)).order_by(Task.waiting_until))]
    for task_id in queued:
        try:
            await _take(task_id)
        except TaskBusy as exc:
            log.info("card %s is not taken for release: %s", task_id, exc)
        except Exception as exc:
            log.warning("card %s is not taken for release: %s", task_id, type(exc).__name__)
    async with get_session() as s:
        ours = list(await s.scalars(select(Task.task_id).where(
            Task.room == ACCESS_ROOM, Task.lease_holder == NAME, Task.status.in_(HELD_STATUSES))))
    for task_id in ours:
        try:
            await _submit(task_id)
        except TaskBusy as exc:
            log.info("card %s is not submitted: %s", task_id, exc)
        except Exception as exc:
            log.warning("card %s is not submitted: %s", task_id, type(exc).__name__)
