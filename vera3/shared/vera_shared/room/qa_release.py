"""Review at release: the lease kept during a review, the verdict a card needs to close, the delivery receipt."""
from __future__ import annotations

import re

from sqlalchemy import and_, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.owner_block import owner_continue_event
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import SHA, _current, _write, latest, no_code, system_repo
from vera_shared.room.qa_independence import authors_of, is_author, same_worker, verdict_by
from vera_shared.room.review_guard import verification_event
from vera_shared.room.task_errors import TaskBusy


async def preserve_review_lease(db, row, previous):
    if previous and row.lease_until < previous:
        event = await latest(db, row)
        if (event and event.fencing_token == row.fencing_token
                and event.kind in ("qa_submitted", "qa_running", "qa_fallback")):
            row.lease_until = previous


REVIEW_REQUIRED = ("ОТК: сдайте PR и SHA через room_task_qa_submit и дождитесь заключения о коде. "
                   "Если задача выполнена без изменения кода, попросите другого агента "
                   "подтвердить это через room_task_qa_no_code.")


def _confirmed(event, row):
    """Work without code has no version, so the confirmation belongs to the one who did it."""
    return (no_code(event) and event.data.get("project") == row.project
            and same_worker((event.data.get("developer"), event.data.get("developer_instance")),
                            (row.lease_holder, row.holder_instance)))


async def _own_verdict(db, event, row):
    reviewers = verdict_by(event.data or {})
    if not reviewers:
        return False
    authors = (await authors_of(db, [row]))[row.task_id]
    return any(is_author(worker, authors) for worker in reviewers)


def _linked_code(row, kinds=("pr", "url")):
    repo = system_repo(row.project)
    if row.room != "main" or not repo or is_personal(row):
        return False
    pattern = rf"https://github[.]com/zapleoceo/{repo}/pull/[1-9][0-9]*(?:[/?#].*)?"
    return any(isinstance(ref, dict) and ref.get("kind") in kinds
               and re.fullmatch(pattern, str(ref.get("ref") or ref.get("url") or "").strip(), re.I)
               for ref in row.refs or ())


async def require_review(db, row):
    """A verdict belongs to the submitted SHA: neither a new lease number nor a new holder cancels it."""
    event = await latest(db, row)
    if not event or event.kind == "qa_required" and (event.data or {}).get("qa_required") is False:
        if _linked_code(row):
            raise TaskBusy(REVIEW_REQUIRED)
        return
    if (_confirmed(event, row) and not _linked_code(row, ("pr",))
            and not await _back_for_rework(db, row, event)):
        return
    if event.kind not in ("qa_passed", "qa_deployed") or event.data.get("project") != row.project:
        raise TaskBusy(REVIEW_REQUIRED)
    if await _own_verdict(db, event, row):
        raise TaskBusy("ОТК: заключение дал сам держатель карточки или участник разработки. Сдайте этот SHA ещё раз через "
                       "room_task_qa_submit, его проверит другой агент.")
    if await _back_for_rework(db, row, event):
        raise TaskBusy("ОТК: после заключения карточку вернули в очередь. Сдайте итоговый SHA через "
                       "room_task_qa_submit. Если код не менялся, прежнее заключение подтвердится сразу.")


async def _back_for_rework(db, row, event):
    """The card went back to work after the verdict, so whoever took it next has something to change.
    A lease that only ran out is not a return."""
    returned = or_(and_(Event.kind == "released", Event.data["status"].as_string() == "open"),
                   and_(Event.kind == "watchdog_action", Event.data["action"].as_string() == "pm_requeue",
                        Event.data["verify"].as_boolean().is_not(True)),  # only the remainder of a released card
                   Event.kind == "recovered", owner_continue_event(), verification_event())
    return await db.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.id > event.id, returned).limit(1)) is not None


async def delivery(room, task_id, revision, sha, merge, tree, ci, deploy, probe):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_passed",))
        data = old.data
        if (sha != data["sha"] or tree != data["tree"] or ci != data["ci"] or deploy <= 0
                or not SHA.fullmatch(merge) or probe != 200):
            raise TaskBusy("Выпуск не совпадает с проверенной версией")
        url = "https://github.com/zapleoceo/" + data["repo"]
        text = (f"{url}/pull/{data['pr']} · ОТК {sha} · CI {url}/actions/runs/{ci} · "
                f"Прод {merge} · {url}/actions/runs/{deploy} · HTTP 200")
        event = await _write(db, row, "qa_deployed", {**data, "merge": merge, "deploy": deploy,
                             "http": probe}, text, to=row.lease_holder)
        return {"status": event.kind, "revision": event.id}
