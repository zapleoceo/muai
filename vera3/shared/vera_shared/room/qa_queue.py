"""Reading review lists without writing: the queue of submissions, the state per card, a verdict to carry over."""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.privacy import visible
from vera_shared.room.qa import KINDS, SHA, WORKER, _paused, _session, no_code
from vera_shared.room.qa_independence import (
    RESERVE,
    authors_of,
    back_to_server,
    checkout_fallback,
    free_for_person,
    may_review,
    reserve_over,
    reserved_by,
    reserved_until,
    reviewer_of,
    verdict_by,
)
from vera_shared.room.review_guard import verification_after
from vera_shared.room.source_kind import AGENT, SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.timeutil import utc_naive_now


async def pending(room: str, after: int = 0, *, review_only: bool = False, urgent_only=False,
                  reviewer=None, instance=None, cutoff=None, reservations=None, recover_checkout=False) -> list[dict[str, Any]]:
    """The queue of the server, or of one `reviewer`: what he may take now and his own reserves."""
    states = ["qa_submitted", "qa_fallback", "qa_running"]
    if not reviewer and not review_only:
        states.append("qa_passed")
    fields = ("repo", "pr", "sha", "ci", "base", "tree")
    if review_only:
        fields += ("job", "run", "developer")
    now = utc_naive_now()
    items = []
    async with get_session() as db:
        who = await reviewer_of(db, reviewer, instance) if reviewer else None
        ids = select(func.max(Event.id)).where(Event.room == room, Event.kind.in_(KINDS)).group_by(Event.task_id)
        q = select(Event, Task).join(Task, (Task.room == Event.room) & (Task.task_id == Event.task_id)).where(
            Event.id.in_(ids), Event.kind.in_(states), visible(Event.room, Event.task_id),
            ~verification_after(Event.id, Event.room, Event.task_id),
            Task.lease_until > now,
            Task.status.in_(HELD_STATUSES)).order_by(Event.id).limit(30)
        if urgent_only:
            q = q.where((Task.priority == 0) | (Event.kind == "qa_running"))
        while rows := (await db.execute(q.where(Event.id > after))).all():
            labels = await attention_map(db, [row for _, row in rows], now)
            authors = await authors_of(db, [row for _, row in rows]) if who else {}
            for e, row in rows:
                after = e.id
                if row.project != e.data["project"] or _paused(row, labels[room, row.task_id]):
                    continue
                extra = {}
                manual = e.kind == "qa_fallback" and e.data.get("manual")
                if who:
                    mine = manual and reserved_by(e, who) and not reserve_over(e, now)
                    if (not (mine or free_for_person(e, now))
                            or await may_review(db, row, who, authors[row.task_id])):
                        continue
                    if mine:
                        extra["manual_until"] = reserved_until(e).isoformat() + "Z"
                elif e.kind == "qa_fallback" and not back_to_server(e, now):
                    if recover_checkout and checkout_fallback(e):
                        extra.update(checkout_recovery=True, ci_attempt=e.data.get("ci_attempt"))
                    else:
                        if reservations is not None and row.priority == 0 and manual:
                            reservations.append(reserved_until(e))
                        continue
                ready = e.at + RESERVE if e.kind == "qa_fallback" else e.at
                if cutoff and row.priority != 0 and e.kind != "qa_running" and ready >= cutoff:
                    continue
                items.append({"revision": e.id, "task_id": e.task_id, "state": e.kind,
                              **{k: e.data.get(k) for k in fields}, **extra})
                if len(items) == 30:
                    return items
            if len(rows) < 30:
                break
    return items


async def prior_verdict(room, task_id, repo, sha, developer, *, pr, base, tree, ci, ci_attempt, session=None):
    """The review this card already has for the SHA, unless its reviewer now holds the card.

    Require the same pull, base, tested tree and exact CI attempt. Incomplete evidence cannot authorize reuse.
    The caller carrying a verdict passes the transaction holding the card lock.
    """
    if (not pr or not base or not tree or type(ci) is not int or ci < 1
            or type(ci_attempt) is not int or ci_attempt < 1):
        return None
    async with _session(session) as db:
        row = await db.get(Task, (room, task_id))
        if not row:
            return None
        authors = (await authors_of(db, [row]))[task_id]
        events = await db.scalars(select(Event).where(
            Event.room == room, Event.task_id == task_id, Event.kind.in_(("qa_passed", "qa_rejected")))
            .order_by(Event.id.desc()))
        for event in events:
            data = event.data or {}
            reviewer = data.get("reviewed_by") or data.get("reviewer")
            if (data.get("repo") == repo and data.get("sha") == sha and reviewer
                    and (reviewer != developer or row.lease_holder == developer)
                    and data.get("pr") == pr and data.get("base") == base and data.get("tree") == tree
                    and data.get("ci") == ci and type(data.get("ci_attempt")) is int
                    and data["ci_attempt"] == ci_attempt and data.get("ci_status") == "success" and data.get("review")):
                reviewers = verdict_by(data)
                if not reviewers or any([await may_review(db, row, who, authors) for who in reviewers]):
                    continue
                return {"approved": event.kind == "qa_passed", "reason": data["review"], "reviewed_by": reviewer,
                        "carried_from": event.id, "reviewer_instance": data.get("reviewer_instance")}
    return None


async def prior_landed_pass(room, task_id, repo, pr, sha, *, session=None):
    """Most recent actual verdict must approve this exact revision, independently.

    The caller must still validate the landed PR, historical CI and checkout proof;
    repeat this read in the same transaction holding the card lock before carrying.
    A technical rejection/fallback has no review and cannot replace a real verdict.
    """
    async with _session(session) as db:
        row = await db.get(Task, (room, task_id))
        if not row:
            return None
        events = await db.scalars(select(Event).where(
            Event.room == room, Event.task_id == task_id, Event.kind.in_(("qa_passed", "qa_rejected")))
            .order_by(Event.id.desc()))
        for event in events:
            data = event.data or {}
            if not data.get("review"):
                continue
            if (event.kind != "qa_passed" or data.get("project") != row.project
                    or data.get("reviewer") != event.agent
                    or event.source_kind != (SERVICE if event.agent == WORKER else AGENT)
                    or any(data.get(k) != v for k, v in (("repo", repo), ("pr", pr), ("sha", sha)))
                    or data.get("ci_status") != "success" or type(data.get("ci")) is not int
                    or data["ci"] <= 0 or type(data.get("ci_attempt")) is not int or data["ci_attempt"] < 1
                    or not all(SHA.fullmatch(str(data.get(k) or "")) for k in ("base", "tree"))):
                return None
            reviewers = verdict_by(data)
            authors = (await authors_of(db, [row]))[task_id]
            if not reviewers or any([await may_review(db, row, who, authors) for who in reviewers]):
                return None
            return {"reason": data["review"], "reviewed_by": data.get("reviewed_by") or data["reviewer"],
                    "reviewer_instance": data.get("reviewer_instance"), "carried_from": event.id,
                    "ci": data["ci"], "ci_attempt": data["ci_attempt"], "base": data["base"], "tree": data["tree"],
                    "coverage": data.get("coverage"), "policy": data.get("policy")}
    return None

async def instructions(room, tasks):
    if not tasks:
        return {}
    async with get_session() as db:
        ids = select(func.max(Event.id)).where(
            Event.room == room, Event.task_id.in_([t["task_id"] for t in tasks]),
            Event.kind.in_(KINDS)).group_by(Event.task_id)
        events = await db.scalars(select(Event).where(Event.id.in_(ids),
                                                      ~verification_after(Event.id, Event.room, Event.task_id)))
        return {e.task_id: {"state": e.kind, "revision": e.id, "sha": (e.data or {}).get("sha"),
                            **({"no_code": True} if no_code(e) else {})}
                for e in events}
