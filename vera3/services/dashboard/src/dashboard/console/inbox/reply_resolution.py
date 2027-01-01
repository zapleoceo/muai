"""Explicit dismissal of an ordinary reply, not a new triage or an outgoing message."""
from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_inbox import InboxItemRow as Mirror
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.read_policy import MESSENGERS, Row, signals
from vera_shared.pult_bridge import ACTOR, VIA_MCP
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import recovery
from dashboard.console.studio_team import state as st


def revision(receipt: Row | None) -> str | None:
    """CAS for a final ordinary reply; the receipt itself is not permission to dismiss."""
    if (not isinstance(receipt, dict) or receipt.get("decision") != "memory"
            or receipt.get("dispatcher_reaction") != "reply_needed"
            or receipt.get("reaction") in ("security_alert", "expected", "finance", "payment_notice", "to_finance")
            or receipt.get("security") is not None or receipt.get("tx_id") is not None
            or any(receipt.get(key) for key in (
                "review", "question", "answer_unresolved", "owner_closed", "owner_resolved", "manual_review",
                "task_id", "task_ids", "pm_preparing", "owner_action_id", "urgent", "agent_instruction",
                "reply_dismissal", "alarm", "finance", "handover", "owner_decision", "manual_override", "manual_decision"))):
        return None
    return hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def candidate(row: Row) -> str | None:
    """The row's current triage must also leave no known alarm outside the receipt."""
    if (row.get("source") not in MESSENGERS or row.get("status") != "done"
            or any(s.get("type") in ("anomaly", "security_alert", "security") for s in signals(row))):
        return None
    return revision(row.get("receipt"))


def _idle(job: Row | None) -> bool:
    return job is None or job == {} or (isinstance(job, dict) and not any(job.get(key) for key in
                                        ("due", "fence", "revisit", "manual_review"))
                                        and job.get("state") in ("decided", "existing", "excluded"))


async def dismiss(event_id: int, expected_revision: str) -> Row:
    agent = VIA_MCP.get()
    actor = ACTOR.get() if agent else "owner"
    if not actor:
        raise HTTPException(403, "Не определён исполнитель")
    rows = await repo.events(ident=event_id)
    chats = await repo.work_chats()
    if (not rows or rows[0]["source"] not in MESSENGERS
            or not recovery._eligible(rows[0], chats) or await repo.existing([event_id])):
        raise HTTPException(404, "Входящее недоступно")
    key = str(event_id)
    async with st.atomic(), st._use() as db:
        # The same lock order as the answer writer; no external calls under the locks.
        job = await st.find(jobs.INPUT, key)
        event = await db.get(Event, event_id, with_for_update=True)
        question = await st.find("inbox_clarification", key)
        receipt = await st.find(repo.RECEIPT, key)
        mirror = await db.scalar(select(Mirror).where(
            Mirror.source_kind == "event", Mirror.source_ref == key).with_for_update())
        fresh = ({**rows[0], "project": event.project, "meta": event.metadata_ or {},
                  "content": event.content_text, "triage": event.triage_metadata, "status": event.triage_status,
                  "receipt": receipt}
                 if event else None)
        if (not fresh or event.triage_status != "done" or not recovery._eligible(fresh, chats)
                or not receipt or not mirror or mirror.kv_receipt != receipt or candidate(fresh) != expected_revision
                or mirror.status != "decided" or mirror.kind not in (None, "message")
                or mirror.reaction in ("security_alert", "expected", "to_finance", "needs_owner", "assign")
                or not _idle(job) or not _idle(mirror.kv_job)
                or question and question.get("status") != "resolved"
                or await recovery.guarded(db, event_id, receipt)):
            raise HTTPException(409, "Входящее изменилось или требует отдельного решения. Обновите страницу")
        if await repo.existing([event_id]) or await repo.voice_owned(event_id):
            raise HTTPException(409, "Входящее связано с другой работой")
        result = {**receipt, "reaction": "memory", "dispatcher_reaction": "no_action",
                  "reason": "Агент отметил, что ответ не требуется." if agent else "Владелец отметил: ответ не требуется.",
                  **({"manual_decision": True} if agent else {"owner_resolved": True}),
                  "reply_dismissal": {"by": actor, "at": jobs.stamp(utc_naive_now()),
                                      "previous_reason": receipt.get("reason"),
                                      "previous_reaction": receipt.get("reaction"),
                                      "previous_dispatcher_reaction": "reply_needed", "revision": expected_revision}}
        await st.put(repo.RECEIPT, key, result)
        # Migration 091 mirrors the receipt. A failed trigger must not report success.
        if db.get_bind().dialect.name == "postgresql":
            await db.flush()
            kept = await db.scalar(select(Mirror.kv_receipt).where(Mirror.id == mirror.id))
            if kept != result:
                raise HTTPException(503, "Не удалось сохранить решение. Входящее не изменено")
    return {"dismissed": True}
