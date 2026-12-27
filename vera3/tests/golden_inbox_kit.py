"""Golden inbox: invented inputs with the expected route, run through the real triage code.

Used by unit/test_golden_inbox.py (scripted models) and golden_inbox_live.py (real models)."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from uuid import uuid4

from dashboard.console.inbox import worker
from dashboard.console.studio_team import state as st
from golden_inbox_cases import Case
from server_dispatcher.live import TARGET_S
from server_dispatcher.queue_client import QueueResult
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import alarm, jobs, repo
from vera_shared.inbox import event_repo as inbox
from vera_shared.inbox import read_policy as policy
from vera_shared.inbox.clarification import (
    KIND as QUESTION,
)
from vera_shared.inbox.clarification import (
    answer_clarification,
    request_clarification,
)
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.inbox.dispatch_core.context_client import ContextResult
from vera_shared.inbox.dispatch_core.decide import Ports, QueuePort
from vera_shared.inbox.dispatch_core.decide_row import decide_row
from vera_shared.inbox.dispatch_core.owner_rules import load_owner_rules
from vera_shared.inbox.policy import QUESTION as QUESTION_TEXT
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND, load_project_rules
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.inbox.wake import MEDIA, TRIAGE, wake
from vera_shared.office.intake_common import office_room
from vera_shared.pult_bridge import ACTOR, VIA_MCP
from vera_shared.room.personal import private_project
from vera_shared.timeutil import utc_naive_now

MAILBOX = "owner@example.test"
OPEN_CARD = "golden-open-card"


@dataclass(frozen=True)
class Seen:
    outcome: str
    calls: int
    failed_calls: int
    shared: str  # everything written to cards and alarms
    journal: str = ""  # the receipt of the decision


class Scripted:
    """A queue that always gives the answer written in the case."""

    def __init__(self, queue: str, answer: dict[str, Any] | str | None) -> None:
        self.queue, self.answer = queue, answer

    async def readiness_error(self) -> str | None:
        return None

    async def ask(self, _messages: list[dict[str, str]], _deadline_s: float, _idem_key: str, /) -> QueueResult:
        if self.answer is None:
            raise AssertionError("the case has no scripted answer for this call")
        if self.answer == "timeout":
            return QueueResult("timeout", 1, error_kind="deadline")
        text = "not json" if self.answer == "broken" else json.dumps({"confidence": 0.95, **self.answer})
        return QueueResult("ok", 1, text=text, route={"queue": self.queue, "version": 1})


class Counted:
    """Counts the calls of any queue."""

    def __init__(self, port: QueuePort) -> None:
        self.port, self.queue, self.calls, self.failed = port, port.queue, 0, 0

    async def readiness_error(self) -> str | None:
        return await self.port.readiness_error()

    async def ask(self, messages: list[dict[str, str]], deadline_s: float, idem_key: str, /) -> QueueResult:
        self.calls += 1
        result = await self.port.ask(messages, deadline_s, idem_key)
        self.failed += result.outcome != "ok"
        return result


class Thread:
    """The context service: the conversation of the case and its open card."""

    def __init__(self, case: Case) -> None:
        self.case = case

    async def event(self, event_id: int, _budget_ms: int, /) -> ContextResult:
        text = self.case.later.get("text", self.case.text)
        thread = [{"event_id": event_id, "at": "", "author": self.case.sender, "text": t}
                  for t in (*self.case.thread, text, *self.case.after)]
        cards = [OPEN_CARD] if self.case.open_card else []
        return ContextResult({"thread": thread, "author": {"name": self.case.sender, "role": None},
                              "open_tasks": cards, "degraded": False}, "ok")


def scripted_ports(case: Case) -> Ports:
    return Ports(context=Thread(case), queue=Scripted("agent.office", case.model), owner_rules=load_owner_rules,
                 project_rules=load_project_rules, second=Scripted("agent.office.qa", case.second))


def _meta(case: Case, ident: int) -> dict[str, Any]:
    chat = str(990_000_000 + ident)
    base: dict[str, Any] = {"direction": "received"}
    if case.source == "gmail":
        base |= {"from": f"{case.sender} <sender{ident}@example.com>", "to": MAILBOX, "subject": case.subject,
                 "thread_id": f"golden-{ident}"}
    elif case.source == "vera_chat":
        base = {"role": "user", "private": True}
    elif case.source in ("telegram", "whatsapp", "slack"):
        base |= {"chat_id": chat, "sender_id": chat, "msg_id": ident, "author_role": "counterparty"}
    return base | case.meta


def _content(case: Case, text: str) -> str:
    return f"Author: {case.sender}\nDirection: received\n---\n{text}" if text else ""


def _triage(facts: dict[str, Any]) -> dict[str, Any]:
    return {"needs_action": facts.get("action", False), "signals": facts.get("signals", [])}


async def prepare_inbox() -> None:
    cfg = await worker.configure(True)
    await st.put("inbox", "config", {**cfg, "fast_dispatch": True})


async def _arrive(case: Case, ident: int) -> None:
    now = utc_naive_now()
    at, meta = now - timedelta(days=case.days_ago), _meta(case, ident)
    account = case.account or (MAILBOX if case.source == "gmail" else None)
    async with get_session() as db:
        db.add(EventRow(
            id=ident, source=case.source, source_event_id=f"golden-{ident}", account=account,
            content_text=_content(case, case.text), project=case.project, occurred_at=at, received_at=now,
            metadata_=meta, triage_status=case.status, importance=case.importance, nature=case.nature,
            triage_metadata=_triage({"action": case.action, "signals": case.signals}) if case.status == "done" else None))
        if case.chat_project:
            db.add(ProjectMembershipRow(project=case.chat_project, kind="chat", key=str(meta["chat_id"]), source="test"))
        if case.open_card and not await db.get(RoomTaskRow, (office_room(), OPEN_CARD)):
            db.add(RoomTaskRow(room=office_room(), task_id=OPEN_CARD, title="Открытое дело", status="open",
                               project="personal", created_by="test", refs=[]))
    # In production the trigger of migration 091 does it. SQLite has no trigger.
    await repo.admit(InboxCandidate("event", str(ident), ident, source=case.source, account=account,
                                    received_at=now, occurred_at=at, kind="message"))


async def _answered(case: Case, ident: int) -> None:
    await st.put(inbox.RECEIPT, str(ident), {"decision": "memory", "review": True, "dispatcher_reaction": "needs_owner"})
    if case.learned:
        await st.put(PROJECT_RULES_KIND, case.learned, {"text": "Вопросы проекта ведёт исполнитель."})
    async with get_session() as db:
        assert await request_clarification(db, ident, QUESTION_TEXT if case.learned else "Как поступить с этим сообщением?")
    # The signed request of the Pult sets both marks.
    by, actor = VIA_MCP.set(case.helper), ACTOR.set("claude-duet" if case.helper else None)
    try:
        async with get_session() as db:
            assert await answer_clarification(db, ident, case.answer)
    finally:
        ACTOR.reset(actor)
        VIA_MCP.reset(by)


async def _pass(case: Case, ident: int, ports: Ports) -> None:
    job = await st.find(jobs.INPUT, str(ident)) or {}
    # The fence is a part of the idempotency key, so another run never gets an old answer of the Broker.
    ticket = await st.put(jobs.INPUT, str(ident), {**{k: v for k, v in job.items() if k != "due"},
                                                   "state": "queued", "fence": uuid4().hex})

    async def agent(row: dict[str, Any], budget: float) -> dict[str, Any]:
        return (await decide_row(ports, ticket, row, budget))[0]

    await rapid.process_event(ticket, agent=agent, target_s=TARGET_S)


async def _finish_reading(case: Case, ident: int) -> bool:
    """The first triage or the media worker ends. True when that made the dispatcher look again."""
    later = case.later
    async with get_session() as db:
        row = await db.get(EventRow, ident)
        assert row
        row.triage_status, row.triage_metadata = "done", _triage(later)
        row.importance = later.get("importance", row.importance)
        row.project = later.get("project", row.project)
        if "text" in later:
            row.content_text = _content(case, later["text"])
    return await wake(ident, MEDIA if case.status == "media_pending" else TRIAGE)


async def observe(ident: int) -> tuple[str, str]:
    """What the input became, and the text that left the inbox for cards and alarms."""
    key = str(ident)
    receipt, raised = await st.find(inbox.RECEIPT, key), await st.find(alarm.KIND, key)
    asked = await st.find(QUESTION, key)
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), f"vera-inbox-{ident}"))
        shared = f"{raised or ''} {card.title} {card.next_action}" if card else str(raised or "")
    if raised:
        return "alarm", shared
    if receipt is None:
        rows = await inbox.events(ident=ident)
        skip = policy.skip_outcome(rows[0] if rows else None, await inbox.work_chats())
        return ("jira" if skip and skip[0] == "work" else "skipped" if skip else "wait"), shared
    if hand := receipt.get("handover"):
        return ("duet" if hand == "owner" else hand), shared
    if asked and asked["status"] == "open":
        return "question", shared
    if receipt["decision"] in ("pending", "work"):
        return ("wait" if receipt["decision"] == "pending" else "jira"), shared
    if receipt.get("reaction") == "finance":
        return "finance", shared
    if receipt.get("task_id"):
        if receipt["task_id"] == OPEN_CARD:
            return "linked", shared
        return ("duet" if card and private_project(card.project) else "card"), shared
    if receipt.get("review"):
        return "question", shared
    return ("reply" if receipt.get("dispatcher_reaction") == "reply_needed" else "closed"), shared


async def run_case(case: Case, ident: int, ports: Ports) -> Seen:
    first = Counted(ports.queue)
    second = Counted(ports.second) if ports.second else None
    ports = replace(ports, queue=first, second=second)
    await _arrive(case, ident)
    if case.answer:
        await _answered(case, ident)
    await _pass(case, ident, ports)
    if case.later and await _finish_reading(case, ident):
        await _pass(case, ident, ports)
    outcome, shared = await observe(ident)
    asked = [port for port in (first, second) if port]
    return Seen(outcome, sum(p.calls for p in asked), sum(p.failed for p in asked), shared,
                str(await st.find(inbox.RECEIPT, str(ident)) or ""))
