"""One request through the whole Office for tests/integration/test_office_flow_pg.py.

Every step calls the function that the services call. Only the model, the context service and Telegram are fakes.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from bot_telegram.office_alarms import post_alarm
from bot_telegram.office_closures import pass_once
from bot_telegram.office_notice_worker import send_next_notice
from bot_telegram.office_questions import send_next
from bot_telegram.owner_mail_worker import deliver_due
from server_dispatcher import live
from server_dispatcher.queue_client import QueueResult
from sqlalchemy import func, select, update
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.dispatch_core.context_client import ContextResult
from vera_shared.inbox.dispatch_core.decide import Ports
from vera_shared.inbox.dispatch_core.owner_rules import OwnerRules
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.ingest import insert_events
from vera_shared.room import qa_submit, qa_take, qa_verdict
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.office_notice import manage_notice
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lifecycle import release
from vera_shared.room.task_queue import next_task
from vera_shared.room.task_take import claim
from vera_shared.timeutil import utc_naive_now

ROOM = "main"  # the closure notice serves only the owner's Office room
EXECUTOR, REVIEWER = "claude-duet", "dot"
OWNER, BOT = 700001, 700002
ASSIGN = QueueResult("ok", 1, text=json.dumps({"reaction": "assign", "confidence": 0.97}),
                     route={"queue": "agent.office", "version": 1})


class Telegram:
    """The owner's chat. Each pass runs every sender of the bot that may write there."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def __call__(self, html: str, plain: str) -> int:
        self.sent.append(plain)
        return 4000 + len(self.sent)

    async def deliver(self) -> list[str]:
        since = datetime.now(UTC) - timedelta(minutes=5)
        for _ in range(3):
            await send_next_notice(self, since)
            await post_alarm()
            await pass_once(since, utc_naive_now())
            await deliver_due(self, utc_naive_now())
            await send_next(self, OWNER, BOT)
        return self.sent


class Model:
    queue = "agent.office"

    def __init__(self, answer: QueueResult) -> None:
        self.answer = answer
        self.asked = 0

    async def readiness_error(self) -> str | None:
        return None

    async def ask(self, messages: list[dict[str, str]], deadline_s: float, idem_key: str) -> QueueResult:
        self.asked += 1
        return self.answer


class Context:
    """The text of the stored event. Without a text the dispatcher never asks the model."""

    async def event(self, event_id: int, budget_ms: int) -> ContextResult:
        async with get_session() as db:
            text = await db.scalar(select(EventRow.content_text).where(EventRow.id == event_id))
        return ContextResult({"thread": [{"text": text}]}, "ok")


async def _rules() -> OwnerRules:
    return OwnerRules(text="", version="test", origin="test")


async def arrive(text: str, *, source: str, meta: dict[str, Any]) -> str:
    """A connector stores the event, the trigger queues it. Returns the id of its future card."""
    now = utc_naive_now()
    [event] = await insert_events([{
        "source": source, "source_event_id": "flow-1", "account": "fixture", "project": "personal",
        "content_text": text, "metadata_": meta, "occurred_at": now, "received_at": now}])
    return f"vera-inbox-{event['event_id']}"


async def triage(answer: QueueResult = ASSIGN) -> bool:
    """One pass of the live dispatcher. False: no input is due."""
    ticket = await jobs.reserve(jobs.INPUT)
    if ticket is None:
        return False
    model = Model(answer)
    _, _, fault = await live._handle(Ports(Context(), model, _rules), ticket, process_event=rapid.process_event)
    assert (fault, model.asked) == (None, 1)
    return True


async def card(task_id: str) -> Task | None:
    async with get_session() as db:
        return await db.get(Task, (ROOM, task_id))


async def require_code_review(task_id: str) -> None:
    async with get_session() as db:
        await record_event(db, room=ROOM, task_id=task_id, kind="qa_required", agent="office_dashboard",
                           source_kind="service", data={"role": "developer", "qa_required": True})


async def expire(task_id: str) -> None:
    async with get_session() as db:
        await db.execute(update(Task).where(Task.room == ROOM, Task.task_id == task_id).values(
            lease_until=utc_naive_now() - timedelta(minutes=1)))


@dataclass
class Worker:
    """A session of the executor with its own registration."""
    session: str
    instance: str
    fence: int = 0

    @classmethod
    async def enter(cls, session: str) -> Worker:
        made = await register_instance(principal=EXECUTOR, session=session, label=session)
        return cls(session, made["instance"])

    async def take_next(self) -> str | None:
        """What the queue itself gives out."""
        got = await next_task(room=ROOM, agent=EXECUTOR, project=None, lease_seconds=900, session=self.session,
                              account=None, instance=self.instance)
        self.fence = got["fencing_token"] if got else 0
        return got["task_id"] if got else None

    async def take(self, task_id: str) -> None:
        """A card that the session names itself."""
        got = await claim(room=ROOM, task_id=task_id, agent=EXECUTOR, session=self.session, lease_seconds=900,
                          instance=self.instance)
        self.fence = got["fencing_token"]

    def lease(self, task_id: str) -> dict[str, Any]:
        return {"room": ROOM, "task_id": task_id, "agent": EXECUTOR, "fencing_token": self.fence,
                "instance": self.instance}

    async def submit(self, task_id: str, sha: str) -> int:
        return (await qa_submit.submit(**self.lease(task_id), repo="muai", pr=1, sha=sha))["revision"]

    async def close(self, task_id: str, result: str) -> None:
        """Close the card, then the coordinator permits the report to the owner."""
        assert (await release(**self.lease(task_id), status="done", owner_result=result))["status"] == "done"
        async with get_session() as db:
            done = await db.scalar(select(func.max(Event.id)).where(
                Event.room == ROOM, Event.task_id == task_id, Event.kind == "done"))
        allowed = await manage_notice(agent=REVIEWER, task_id=task_id, event_id=done, action="allow",
                                      result=result, check="", start="", spent="")
        assert allowed["state"] == "ready"


async def review(task_id: str, revision: int, sha: str, *, approved: bool, reason: str) -> str:
    """Another agent takes the submission and gives a verdict. The proof is what `manual_proof` reads on GitHub."""
    taken = (await qa_take.take(ROOM, task_id, revision, sha, REVIEWER))["revision"]
    await qa_take.assignment(ROOM, task_id, taken, REVIEWER, sha)
    proof = {"ci": 1, "sha": sha, "base": "b" * 40, "ci_status": "success"}
    return (await qa_verdict.finish(ROOM, task_id, taken, approved, reason, reviewer=REVIEWER, evidence=proof))["status"]
