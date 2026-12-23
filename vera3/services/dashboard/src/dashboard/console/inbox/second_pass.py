"""One more look, by the single triage, at inputs that the old one left waiting for the owner."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.clarification import is_answered
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import jobs, recovery, repo
from dashboard.console.inbox.policy import CHANNELS, Row
from dashboard.console.inbox.triage_mode import unified
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
KEY = ("inbox", "second_pass")
PAGE = 4
# Older inputs would be closed by the archive rule without being read.
WINDOW = timedelta(days=7)


def _stuck(receipt: Row, question: Row, ident: int) -> bool:
    if receipt.get("decision") != "memory":
        return False
    if receipt.get("answer_unresolved"):
        return is_answered(question, ident)
    return receipt.get("dispatcher_reaction") == "reply_needed" and not receipt.get("review")


async def _boundary() -> str:
    """Fixed at the first run, so decisions of the single triage never get here."""
    async with st.atomic():
        mark = await st.find(*KEY)
        if not mark:
            mark = {"before": jobs.stamp(utc_naive_now())}
            await st.put(*KEY, mark)
        return mark["before"]


async def _requeue(ident: int, before: str) -> bool:
    key = str(ident)
    async with st.atomic(), st._use() as db:
        cfg = await st.find("inbox", "config") or {}
        if not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused"):
            return False
        # Same lock order as the answer writer: job, event, question, receipt.
        job = await st.find(jobs.INPUT, key) or {}
        if any(job.get(name) for name in ("second_pass", "due", "fence", "revisit", "task")):
            return False
        event = await db.get(Event, ident, with_for_update=True)
        if not event or event.source not in CHANNELS or event.triage_status == "hidden":
            return False
        question = await st.find(QUESTION, key) or {}
        receipt = await st.find(repo.RECEIPT, key) or {}
        if (not _stuck(receipt, question, ident) or receipt.get("at", "") >= before
                or await recovery.guarded(db, ident, receipt)):
            return False
        now = jobs.stamp(utc_naive_now())
        answered = is_answered(question, ident)
        kept = {k: v for k, v in receipt.items() if k not in ("answer_unresolved", "dispatcher_reaction")}
        await st.put(repo.RECEIPT, key, {**kept, "decision": "pending", "review": False,
                                         "reason": "Повторный разбор", "clarification": answered})
        await st.put(jobs.INPUT, key, {
            "state": "queued", "at": jobs.stamp(event.received_at), "due": now, "second_pass": now,
            "rechecks": 1, **({"clarification": True} if answered else {})})
        return True


async def requeue_old(after: int = 0) -> int:
    """A small page per call, only while no live input waits. Returns the cursor of the next page."""
    if not unified():
        return 0
    now = utc_naive_now()
    before = await _boundary()
    if datetime.fromisoformat(before) < now - WINDOW:
        return 0
    receipt, job = aliased(Item), aliased(Item)
    key = cast(Event.id, String)
    async with get_session() as db:
        if await db.scalar(select(Item.id).where(
                Item.kind == jobs.INPUT, Item.body["due"].as_string() <= jobs.stamp(now)).limit(1)):
            return after
        ids = list(await db.scalars(
            select(Event.id).join(receipt, (receipt.kind == repo.RECEIPT) & (receipt.id == key))
            .outerjoin(job, (job.kind == jobs.INPUT) & (job.id == key))
            .where(Event.id > after, Event.source.in_(CHANNELS), Event.triage_status != "hidden",
                   Event.occurred_at > now - WINDOW,
                   receipt.body["decision"].as_string() == "memory",
                   receipt.body["task_id"].as_string().is_(None),
                   receipt.body["at"].as_string() < before,
                   or_(receipt.body["answer_unresolved"].as_boolean().is_(True),
                       receipt.body["dispatcher_reaction"].as_string() == "reply_needed"),
                   job.body["due"].as_string().is_(None), job.body["second_pass"].as_string().is_(None))
            .order_by(Event.id).limit(PAGE)))
    if ids:
        linked = await repo.existing(ids)
        chats = await repo.work_chats()
        eligible = {row["id"] for row in await repo.events(ids=ids) if recovery._eligible(row, chats)}
        queued = 0
        for ident in ids:
            if ident in eligible and ident not in linked:
                queued += await _requeue(ident, before)
        if queued:
            log.info("inbox second pass: %d inputs queued", queued)
    return ids[-1] if len(ids) == PAGE else 0
