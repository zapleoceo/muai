"""Taking a submission into review: a manual reserve of one reviewer, or the start of the automatic review."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.office.full_brief import whole_step
from vera_shared.room import qa_batch, qa_probe
from vera_shared.room.qa import (
    KINDS,
    SHA,
    WORKER,
    _current,
    _guard,
    _server,
    _session,
    _write,
    latest,
)
from vera_shared.room.qa_independence import (
    LEASE,
    RESERVE,
    checkout_fallback,
    free_for_person,
    require_independent,
    reserved_by,
    reserved_until,
    reviewer_of,
)
from vera_shared.room.qa_switch import engine_takes
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now


async def requires_checkout_receipt(db: AsyncSession, event: Event) -> bool:
    data = event.data or {}
    if (data.get("checkout_fallback") is True
            or event.source_kind == SERVICE and checkout_fallback(event)):
        return True
    submission = data.get("submission")
    if data.get("manual") is not True or type(submission) is not int or not 0 < submission < event.id:
        return False
    # Old reservations dropped the marker. Read the contiguous reservation chain back to its offer.
    prior_events = await db.scalars(select(Event).where(
        Event.room == event.room, Event.task_id == event.task_id, Event.kind.in_(KINDS),
        Event.id >= submission, Event.id < event.id,
    ).order_by(Event.id.desc()))
    for prior in prior_events:
        payload = prior.data or {}
        anchor = payload.get("submission", prior.id)
        if (prior.kind != "qa_fallback" or type(anchor) is not int or anchor != submission
                or any(payload.get(k) != data.get(k) for k in ("project", "repo", "pr", "sha"))):
            break
        if payload.get("manual") is not True:
            return prior.source_kind == SERVICE and checkout_fallback(prior)
    return False


async def take(room, task_id, revision, sha, reviewer, instance=None):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_submitted", "qa_fallback", "qa_running"))
        who = await reviewer_of(db, reviewer, instance)
        await require_independent(db, row, who)
        if not free_for_person(old, utc_naive_now()):
            raise TaskBusy(f"Проверку уже взял {old.data.get('recipient') or WORKER}, резерв до "
                           f"{reserved_until(old):%H:%M} UTC. После этого срока её можно взять")
        if sha != old.data["sha"]:
            raise TaskBusy(f"Сдан другой SHA: {old.data['sha']}")
        if old.kind == "qa_submitted":
            row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
        # The run and the job of a failed automatic review stay behind: an expired reserve starts a new one.
        data = {**{k: old.data[k] for k in ("repo", "pr", "sha", "developer", "project")},
                "developer_instance": old.data.get("developer_instance"),
                "manual": True, "recipient": reviewer, "recipient_instance": who[1],
                "submission": old.data.get("submission", old.id), "ci": None, "tree": None, "base": None}
        if "package" in old.data:
            data["package"] = old.data["package"]
            data["package_fence"] = old.data.get("package_fence")
        elif old.data.get("single_pr"):
            data["single_pr"] = True
        if await requires_checkout_receipt(db, old):
            data["checkout_fallback"] = True
        event = await _write(db, row, "qa_fallback", data, "Ручная проверка на 20 минут", reviewer)
        return {"status": event.kind, "revision": event.id, "sha": sha, "urgent": row.priority == 0,
                "manual_until": reserved_until(event).isoformat() + "Z"}


async def _assigned(db, row, old, reviewer, instance, sha):
    """A late verdict counts while the revision is current: another reviewer would have changed it."""
    who = await reviewer_of(db, reviewer, instance)
    await require_independent(db, row, who)
    if not reserved_by(old, who):
        raise TaskBusy(f"Проверка записана на {old.data.get('recipient')}. Возьмите её через room_task_qa_take")
    if sha != old.data["sha"]:
        raise TaskBusy(f"Сдан другой SHA: {old.data['sha']}")
    return who


@qa_probe.outside_lock
async def assignment(room, task_id, revision, reviewer, sha, instance=None):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_fallback",))
        await _assigned(db, row, old, reviewer, instance, sha)
        if "package" in old.data and (response := await qa_batch.check(db, row, old)):
            return response
        data = dict(old.data)
        if await requires_checkout_receipt(db, old):
            data["checkout_fallback"] = True
        return data


async def start(room, task_id, revision, ci, base, tree, *, run=None, session=None, ci_span=None, ci_attempt=None, recover_checkout=False):
    """`run` is the engine event that performs the review. Without it the caller is the MCP worker.

    `ci_span` is the start and the end of the CI run as GitHub recorded them.
    `ci_attempt` identifies the checkout receipt verified by the engine; legacy/manual starts omit it."""
    if not SHA.fullmatch(base) or (ci is not None and (ci <= 0 or not SHA.fullmatch(tree))):
        raise ValueError("Не подтверждена версия PR")
    if ci_attempt is not None and (type(ci_attempt) is not int or ci_attempt < 1 or ci is None):
        raise ValueError("Не подтверждена попытка CI")
    async with _session(session) as db:
        recovered = (ci, ci_attempt, base, tree) if recover_checkout and ci_attempt and run is not None else None
        row, old = await _server(db, room, task_id, revision, recovered=recovered)
        if old.kind == "qa_running" and old.data.get("job"):
            return old.id, old.data, ""
        if run is None and engine_takes(task_id, old.kind, old.data):
            raise TaskBusy("Новые проверки начинает движок департаментов")
        if old.kind == "qa_running" and old.at > utc_naive_now() - timedelta(minutes=5):
            raise TaskBusy("ОТК уже выполняется")
        data = {**old.data, "ci": ci, "base": base, "tree": tree, "submission": old.data.get("submission", old.id)}
        data.pop("checkout_fallback", None)
        data.pop("manual", None)
        data.pop("recipient", None)
        data.pop("recipient_instance", None)
        data.pop("run", None)
        if run is not None:
            data["run"] = run
        data.pop("ci_attempt", None)
        if ci_attempt is not None:
            data["ci_attempt"] = ci_attempt
        data.pop("ci_span", None)
        if ci_span:
            data["ci_span"] = ci_span
        # The engine may need several turns for a long change, so it holds the lease like the submission did.
        row.lease_until = max(row.lease_until, utc_naive_now() + (RESERVE if run is None else LEASE))
        event = await _write(db, row, "qa_running", data, "Независимый ОТК")
        return event.id, data, f"{row.title}\n{await whole_step(db, row.room, row.task_id, row.next_action) or ''}"


async def running(room, task_id, run):
    """(revision, data, goal) of the review this engine event performs; None once the submission moved on.

    TaskBusy: the card is paused or waits for the owner, the review may go on later.
    """
    async with get_session() as db:
        row = await _locked(db, room, task_id)
        event = await latest(db, row) if row else None
        if (not event or event.kind != "qa_running" or event.data.get("run") != run
                or row.status not in HELD_STATUSES or not row.lease_holder
                or not row.lease_until or row.lease_until <= utc_naive_now() or row.project != event.data["project"]):
            return None
        await _guard(db, row)
        return event.id, dict(event.data), f"{row.title}\n{await whole_step(db, row.room, row.task_id, row.next_action) or ''}"


async def remember_job(room, task_id, revision, job, policy):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_running",))
        event = await _write(db, row, "qa_running", {**old.data, "job": job, "policy": policy},
                             "ОТК ожидает результат Брокера")
        return {"status": event.kind, "revision": event.id}
