"""Repair pending inbox decisions that no longer have a scheduled attempt."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import policy
from vera_shared.inbox.answer_intent import NO_TASK_REASON, is_no_task_answer
from vera_shared.inbox.clarification import KIND, is_answered
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import jobs, recovery, recovery_query, repo
from dashboard.console.inbox.policy import CHANNELS
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
PAGE = 16
GRACE = timedelta(minutes=2)
UNRESOLVED = ("Ответ получен, но применить его не удалось: повторный разбор не дал решения. "
              "Создайте карточку вручную.")


async def _restore(ident, now):
    key = str(ident)
    async with st.atomic(), st._use() as db:
        cfg = await st.find("inbox", "config") or {}
        cutoff = (await st.find("inbox", "recovery") or {}).get("since")
        if (not cutoff or not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused")
                or (cfg.get("until") or "") > st.clock() or ident in (cfg.get("ids") or [])):
            return False
        # Follow the answer writer's lock order. Never overwrite a new attempt.
        job = await st.find(jobs.INPUT, key) or {}
        if (job.get("due") or job.get("fence") or job.get("revisit") or job.get("task")
                or job.get("state") not in {None, "queued", "specialist", "fallback", "manual", "existing", "decided"}):
            return False
        event = await db.get(Event, ident, with_for_update=True)
        if (not event or event.source not in CHANNELS or event.triage_status == "hidden"
                or event.received_at > now - GRACE):
            return False
        question = await st.find(KIND, key) or {}
        receipt = await st.find(repo.RECEIPT, key) or {}
        answered = is_answered(question, ident)
        repeated = (answered and receipt.get("decision") == "memory"
                    and receipt.get("review") is True
                    and receipt.get("dispatcher_reaction") in (None, "needs_owner")
                    and not receipt.get("answer_unresolved"))
        if not repeated and (receipt.get("decision") != "pending" or not answered and (
                receipt.get("review") or job.get("state") in {"existing", "decided"})):
            return False
        if (receipt.get("task_id") or receipt.get("pm_preparing")
                or receipt.get("tx_id") is not None or receipt.get("owner_action_id")
                or receipt.get("dispatcher_reaction") == "to_finance" or receipt.get("reaction") == "finance"
                or await db.scalar(select(recovery_query.protected(key)))
                or await recovery._linked(db, ident)):
            return False
        if not answered:
            since = max(datetime.fromisoformat(cutoff),
                        datetime.fromisoformat(cfg.get("unified_since") or cfg.get("since") or cutoff))
            if (question or recovery._review(receipt) or receipt.get("clarification") or job.get("clarification")
                    or job.get("tail") or job.get("manual_review") or job.get("state") == "manual"
                    or event.received_at < since or event.occurred_at < now - timedelta(days=7)):
                return False
        elif (job.get("state") == "manual" or job.get("manual_review")) and not job.get("tail"):
            return False
        if repeated and job.get("answer_repaired"):
            # One repair did not help. Show it to the owner instead of trying forever.
            await st.put(repo.RECEIPT, key, {**receipt, "clarification": True, "answer_unresolved": True,
                         "dispatcher_reaction": "needs_owner", "reason": UNRESOLVED})
            return False
        stamp = jobs.stamp(now)
        # Restore only the original event. Keep the answer in its private question row.
        body = {"state": "queued", "at": jobs.stamp(event.received_at), "due": stamp,
                "restored_at": stamp, "rechecks": max(1, job.get("rechecks", 0))}
        if job.get("second_pass"):
            body["second_pass"] = job["second_pass"]
        if answered:
            body["clarification"] = True
        if repeated or job.get("answer_repaired"):
            body["answer_repaired"] = True
        if job.get("answer_attempts"):
            body["answer_attempts"] = job["answer_attempts"]
        if repeated or answered and (receipt.get("dispatcher_reaction") == "needs_owner"
                                     or receipt.get("review") or not receipt.get("clarification")):
            clean = {k: v for k, v in receipt.items() if k not in {"dispatcher_reaction", "question"}}
            await st.put(repo.RECEIPT, key, {**clean, "decision": "pending", "review": False,
                         "clarification": True, "reason": "Ответ получен. Повторная проверка Офисом."})
        if job:
            await st.put(jobs.INPUT, key, body)
        else:
            # Never upsert over an attempt created concurrently by the owner.
            db.add(Item(kind=jobs.INPUT, id=key, body={**body, "id": key}))
        return True


def _from_receipt(receipt, key):
    # The text key alone makes PostgreSQL read all events. The numeric one starts from the receipts.
    return ((receipt.kind == repo.RECEIPT) & (receipt.id == key)
            & (Event.id == recovery_query.item_event_id(receipt)))


def _pending(after: int, now: datetime):
    receipt, job, question = aliased(Item), aliased(Item), aliased(Item)
    key = cast(Event.id, String)
    repeated = ((receipt.body["decision"].as_string() == "memory")
                & receipt.body["review"].as_boolean().is_(True)
                & or_(receipt.body["dispatcher_reaction"].as_string().is_(None),
                      receipt.body["dispatcher_reaction"].as_string() == "needs_owner")
                & receipt.body["answer_unresolved"].as_boolean().is_not(True))
    pending = receipt.body["decision"].as_string() == "pending"
    # An open question waits for the owner. It must not take a place on the page.
    answered = ((question.body["room"].as_string() == office_room())
                & (question.body["status"].as_string() == "answered")
                & (question.body["answer"].as_string() != ""))
    return (select(Event.id).join(receipt, _from_receipt(receipt, key))
            .outerjoin(job, (job.kind == jobs.INPUT) & (job.id == key))
            .outerjoin(question, (question.kind == KIND) & (question.id == key))
            .where(Event.id > after, Event.source.in_(CHANNELS), Event.triage_status != "hidden",
                   Event.received_at <= now - GRACE,
                   receipt.body["task_id"].as_string().is_(None), job.body["due"].as_string().is_(None),
                   or_(answered & or_(repeated, pending), question.id.is_(None) & pending
                       & or_(job.id.is_(None), job.body["state"].as_string().in_(("queued", "specialist", "fallback", "manual")))))
            .order_by(Event.id).limit(PAGE))


async def restore_pending(after: int = 0) -> int:
    """One bounded page independent of the archive and of the live queue's load."""
    now = utc_naive_now()
    async with get_session() as db:
        ids = list(await db.scalars(_pending(after, now)))
    if ids:
        linked = await repo.existing(ids)
        chats = await repo.work_chats()
        eligible = {r["id"] for r in await repo.events(ids=ids) if recovery._eligible(r, chats)}
        for ident in ids:
            if ident in linked or ident not in eligible:
                continue
            try:
                if await _restore(ident, now):
                    log.info("Restored an unscheduled inbox decision")
            except Exception as exc:
                log.warning("Pending decision deferred: %s", type(exc).__name__)
    return ids[-1] if len(ids) == PAGE else 0


async def _close(ident: int) -> bool:
    key = str(ident)
    async with st.atomic(), st._use() as db:
        cfg = await st.find("inbox", "config") or {}
        if (not cfg.get("enabled") or cfg.get("fast_paused")
                or (cfg.get("until") or "") > st.clock() or ident in (cfg.get("ids") or [])):
            return False
        # Same lock order as _restore and the answer writer. Never overwrite a new attempt.
        job = await st.find(jobs.INPUT, key) or {}
        if job.get("due") or job.get("fence") or job.get("revisit"):
            return False
        event = await db.get(Event, ident, with_for_update=True)
        if not event or event.source not in CHANNELS or event.triage_status == "hidden":
            return False
        question = await st.find(KIND, key) or {}
        receipt = await st.find(repo.RECEIPT, key) or {}
        if (not receipt.get("answer_unresolved") or not is_answered(question, ident)
                or not is_no_task_answer(question["answer"])
                or receipt.get("reaction") == "payment_notice"
                or await recovery.guarded(db, ident, receipt)):
            return False
        project = await policy.record_answer(db, ident, None, question["answer"], "")
        await st.put(repo.RECEIPT, key, recovery.closed(
            receipt, NO_TASK_REASON, **({"project": project} if project else {})))
        return True


def _unresolved(after: int):
    receipt, question = aliased(Item), aliased(Item)
    key = cast(Event.id, String)
    answered = ((question.body["room"].as_string() == office_room())
                & (question.body["status"].as_string() == "answered")
                & (question.body["answer"].as_string() != ""))
    return (select(Event.id).join(receipt, _from_receipt(receipt, key))
            .join(question, (question.kind == KIND) & (question.id == key))
            .where(Event.id > after, Event.source.in_(CHANNELS), Event.triage_status != "hidden",
                   receipt.body["answer_unresolved"].as_boolean().is_(True),
                   receipt.body["task_id"].as_string().is_(None), answered)
            .order_by(Event.id).limit(PAGE))


async def close_clear_answers(after: int = 0) -> int:
    """One-off repair: an exhausted answer that plainly says "no task" closes without the model.

    Pages of PAGE answered rows with answer_unresolved. Unclear answers stay as they are,
    the returned cursor moves past them so they cannot starve later rows."""
    async with get_session() as db:
        ids = list(await db.scalars(_unresolved(after)))
    for ident in ids:
        try:
            if await _close(ident):
                log.info("Closed an answered inbox input without a task")
        except Exception as exc:
            log.warning("Answered input left unresolved: %s", type(exc).__name__)
    return ids[-1] if len(ids) == PAGE else 0
