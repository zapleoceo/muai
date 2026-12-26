"""An answer is there, but it gave no decision. The next step belongs to DOT and Claude Duet."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow as Event
from vera_shared.inbox.clarification import answer_fields

from dashboard.console.inbox import handover
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.triage_mode import unified

UNRESOLVED = "Ответ получен, но применить его не удалось: {}. Дальше разбирают DOT и Claude Duet."


def unresolved(detail: str) -> Row:
    """No card is possible here, so `stuck_signal` names the input to DOT and Duet."""
    return {"clarification": True, "review": True, "answer_unresolved": True,
            "dispatcher_reaction": "needs_owner", "reason": UNRESOLVED.format(detail)}


async def settle(db: AsyncSession, event: Event, receipt: Row, question: Row) -> Row:
    """The receipt after the last repair. The card is opened here, nobody is asked to do it by hand."""
    if not unified() or receipt.get("project") in handover.JIRA_ONLY:
        return {**receipt, **unresolved("повторный разбор не дал решения")}
    row = {"id": event.id, "source": event.source, **answer_fields(question)}
    task = await handover.open_card(db, row, {**receipt, "importance": receipt.get("importance") or 0}, handover.OWNER)
    clean = {key: value for key, value in receipt.items() if key != "question"}
    return {**clean, "decision": "action", "task_id": task, "review": False, "clarification": True,
            "reason": handover.reason(handover.OWNER), **handover.marks(handover.OWNER)}
