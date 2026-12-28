"""Cards with a long history for the minute supervision, and the same pass over the whole history to compare with."""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any

from dashboard import pm_supervision as pm
from dashboard import pm_waiting
from dashboard import watchdog_blocked as wd
from sqlalchemy import and_, delete, func, or_, select, update
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine
from vera_shared.room.qa import WORKER

NOW = datetime(2026, 12, 20, 12)
SHA, OLD_SHA = "a" * 40, "b" * 40
NOISE = ("progress", "heartbeat", "metadata_updated")


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def card(key: str, **fields: Any) -> RoomTaskRow:
    given = {"status": "in_progress", "created_at": ago(9000), "updated_at": ago(600), "project": "Office",
             "fencing_token": 1, **fields}
    if given["status"] == "in_progress":
        given = {"lease_holder": "claude", "lease_until": NOW + timedelta(hours=9), **given}
    return RoomTaskRow(room="main", task_id=key, created_by="dot", title=key, **given)


def event(key: str, kind: str, minutes: float, data: dict[str, Any] | None = None, agent: str = "claude",
          ) -> RoomTaskEventRow:
    return RoomTaskEventRow(room="main", task_id=key, kind=kind, at=ago(minutes), data=data, agent=agent,
                            fencing_token=1)


def followup(key: str, minutes: float, **data: Any) -> RoomTaskEventRow:
    return event(key, "watchdog_action", minutes, {
        "action": "pm_followup", "due": ago(minutes - 15).isoformat(), "attempt": 1, "state": "blocked", **data},
        agent="watchdog")


def random_cards(count: int, events: int, seed: int = 7) -> list[Any]:
    """`events` is per card. Every kind the supervision reads is there, most of them are ordinary progress."""
    rnd = random.Random(seed)
    made: list[Any] = []
    for number in range(count):
        key = f"r{number}"
        status = rnd.choice(("open", "in_progress", "blocked", "blocked"))

        def moment(chance: float) -> datetime | None:
            return ago(rnd.randint(-300, 300)) if rnd.random() < chance else None  # noqa: B023

        fields: dict[str, Any] = {
            "status": status, "auto_pickup": rnd.random() < .4, "priority": rnd.randint(0, 3),
            "waiting_until": moment(.3), "next_checkpoint_at": moment(.6), "last_progress_at": ago(rnd.randint(1, 400)),
            "waiting_decision_owner": rnd.choice((None, None, None, None, "owner", "dot")),
            "recovery_hold": rnd.random() < .05, "updated_at": ago(rnd.randint(1, 600))}
        if status != "open" and rnd.random() < .7:
            fields |= {"lease_holder": "claude", "lease_until": ago(rnd.randint(-300, 300))}
        made.append(card(key, **fields))
        for minutes in sorted(rnd.sample(range(1, max(events * 3, 900)), events), reverse=True):
            kind = rnd.choice(NOISE) if rnd.random() < .7 else rnd.choice((
                "claimed", "blocked", "released", "waiting", "question", "answered", "ack_answer", "review",
                "resumed", "unblocked", "qa_submitted", "qa_running", "qa_fallback", "qa_rejected", "qa_passed",
                "lease_expired", "rebind", "ci_failed", "watchdog_action", "watchdog_action"))
            sha = rnd.choice((SHA, OLD_SHA))
            if kind == "watchdog_action":
                made.append(followup(key, minutes, action=rnd.choice((
                    "pm_followup", "blocked_dispatch", "checkpoint", "escalate", "note", "owner_question_review")),
                    state=rnd.choice(("blocked", "unassigned")), checked_at=ago(minutes).isoformat(),
                    delivery=rnd.random() < .3))
                continue
            data = {"released": {"status": rnd.choice(("open", "blocked"))}, "ci_failed": {"sha": sha},
                    "qa_fallback": {"manual": rnd.random() < .5, "sha": sha},
                    "qa_submitted": {"sha": sha}, "qa_running": {"sha": sha, "run": 5}}.get(kind)
            made.append(event(key, kind, minutes, data, rnd.choice((WORKER, "other")) if kind == "ci_failed" else "claude"))
    return made


async def store(rows: list[Any]) -> None:
    pm._rounds.clear()
    pm_waiting._quiet.clear()
    async with get_session() as db:
        for table in (RoomTaskAnswerRow, RoomTaskQuestionRow, RoomTaskEventRow, RoomMessageRow, RoomTaskRow,
                      ConsoleStudioItemRow):
            await db.execute(delete(table))
        # The flush order of a mixed list is not the order of the list, and ids decide what is last.
        for batch in ([row for row in rows if not isinstance(row, RoomTaskEventRow)],
                      [row for row in rows if isinstance(row, RoomTaskEventRow)]):
            db.add_all(batch)
            await db.flush()
        await db.commit()


async def ask_owner(key: str, minutes: float) -> None:
    async with get_session() as db:
        question = RoomTaskQuestionRow(room="main", task_id=key, asked_by="claude", question="Which?",
                                       asked_at=ago(minutes))
        db.add(question)
        await db.flush()
        db.add(ConsoleStudioItemRow(kind=pm_engine.MARK, id=str(question.qid), body={"state": pm_engine.WITH_OWNER}))
        await db.commit()


async def decisions() -> dict[str, list[Any]]:
    """Whom the supervision warned, when and with what text, and what it changed on the cards."""
    event_row, message, task = RoomTaskEventRow, RoomMessageRow, RoomTaskRow
    async with get_session() as db:
        return {
            "events": [tuple(row) for row in await db.execute(select(
                event_row.task_id, event_row.kind, event_row.at, event_row.text, event_row.data)
                .where(event_row.source_kind.is_not(None)).order_by(event_row.id))],
            "messages": [tuple(row) for row in await db.execute(select(
                message.task_id, message.to_agent, message.status, message.body).order_by(message.id))],
            "cards": [tuple(row) for row in await db.execute(select(
                task.task_id, task.status, task.next_checkpoint_at, task.responsible, task.lease_holder)
                .order_by(task.task_id))]}


async def passes(*minutes: float) -> list[list[str]]:
    taken = []
    for later in minutes:
        now = NOW + timedelta(minutes=later)
        for step in (wd.dispatch_blocked, pm.reconcile_office):
            async with get_session() as db:
                last = await db.scalar(select(func.max(RoomTaskEventRow.id))) or 0
            taken.append(await step(now))
            async with get_session() as db:  # the database stamps its own clock, the pass runs at `now`
                await db.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.id > last).values(at=now))
                await db.commit()
    return taken


def read_whole_history(monkeypatch: Any) -> None:
    """The supervision as it was: every event of every card, whatever its deadlines are."""
    row = RoomTaskEventRow

    def signals(room: str, keys: list[str]) -> Any:
        kinds = (*pm.SUBMISSIONS, *pm.REVIEW_END, "watchdog_action", "blocked", "released", "answered", "review",
                 "waiting", "question", "ack_answer", "handoff_offer", "rebind", "lease_expired")
        if pm.pm_review_wait.engine_on():
            kinds = (*kinds, "ci_failed")
        return select(row.task_id, row.id, row.kind, row.data, row.at, row.agent, row.fencing_token).where(
            row.room == room, row.task_id.in_(keys), row.kind.in_(kinds)).order_by(row.id.desc())

    def episodes(room: str, keys: list[str]) -> Any:
        return select(row.task_id, row.kind, row.id, row.at).where(
            row.room == room, row.task_id.in_(keys), or_(
                row.kind.in_(("claimed", "unblocked", "resumed", "blocked")),
                and_(row.kind == "released", row.data["status"].as_string() == "blocked"),
                and_(row.kind == "watchdog_action", row.data["action"].as_string().in_(
                    ("blocked_dispatch", "pm_followup"))))).order_by(row.id)

    monkeypatch.setattr(pm, "_history", signals)
    monkeypatch.setattr(pm, "_too_early", lambda *_: False)
    monkeypatch.setattr(wd, "_history", episodes)
